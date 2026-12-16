"""Database configuration and models for Crib statistics."""
import logging
import os
from typing import Optional
from sqlalchemy import create_engine, DateTime, func, inspect, text
from sqlalchemy.orm import sessionmaker, Session, declarative_base, Mapped, mapped_column
from datetime import datetime

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

load_dotenv()  # Load .env file
DATABASE_URL = os.getenv("DATABASE_URL")

# Railway Postgres URLs start with postgres:// but SQLAlchemy needs postgresql://
if DATABASE_URL and DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# Create engine - only if DATABASE_URL is set
engine = None
SessionLocal = None

if DATABASE_URL:
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


class User(Base):
    """Authenticated user records sourced from Google SSO."""
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(primary_key=True, index=True)  # Google 'sub' as stable id
    email: Mapped[str | None] = mapped_column(index=True, nullable=True)
    name: Mapped[str | None] = mapped_column(nullable=True)
    picture: Mapped[str | None] = mapped_column(nullable=True)
    ad_free: Mapped[bool] = mapped_column(default=False)  # Future paid tier toggle
    ad_status_source: Mapped[str | None] = mapped_column(nullable=True)  # e.g. "manual_test", "purchase"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), onupdate=func.now())


class GameResult(Base):
    """Track individual game results with detailed statistics for users."""
    __tablename__ = "game_results"
    
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[str] = mapped_column(index=True)
    opponent_id: Mapped[str] = mapped_column(index=True)
    win: Mapped[bool] = mapped_column()  # True if player won, False if lost
    average_points_pegged: Mapped[float] = mapped_column()  # avg points per hand
    average_pegging_diff: Mapped[float] = mapped_column(default=0.0)  # user avg pegging - computer avg pegging
    average_hand_score: Mapped[float] = mapped_column()
    average_crib_score: Mapped[float] = mapped_column()
    pegging_total: Mapped[int] = mapped_column(default=0)
    hand_total: Mapped[int] = mapped_column(default=0)
    crib_total: Mapped[int] = mapped_column(default=0)
    cut_total: Mapped[int] = mapped_column(default=0)
    pegging_high: Mapped[int] = mapped_column(default=0)
    hand_high: Mapped[int] = mapped_column(default=0)
    crib_high: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


def init_db():
    """Initialize database tables.

    If the database is configured but unreachable (e.g. the hosted Postgres is shut
    down), log a warning and run without a database instead of failing startup.
    Games still work; stats and sign-in data are simply not saved.
    """
    global engine, SessionLocal
    if engine is None:
        logger.info("No DATABASE_URL set; running without a database (stats will not be saved).")
        return
    try:
        Base.metadata.create_all(bind=engine)
    except Exception as e:
        logger.warning(
            "Could not connect to the database; running without it (stats will not be saved). Error: %s", e
        )
        engine.dispose()
        engine = None
        SessionLocal = None
        return
    _ensure_users_columns()
    _ensure_game_results_columns()


def _ensure_users_columns():
    """Best-effort additive schema upgrades for users table."""
    if engine is None:
        return

    try:
        inspector = inspect(engine)
        if "users" not in inspector.get_table_names():
            return

        existing = {c["name"] for c in inspector.get_columns("users")}
        ddl = {
            "ad_free": "BOOLEAN DEFAULT FALSE",
            "ad_status_source": "TEXT",
        }

        with engine.begin() as conn:
            for col, col_type in ddl.items():
                if col in existing:
                    continue
                conn.execute(text(f"ALTER TABLE users ADD COLUMN {col} {col_type}"))
    except Exception as e:
        print(f"Warning: failed to ensure users columns: {e}")


def _ensure_game_results_columns():
    """Best-effort additive schema upgrades for existing deployments."""
    if engine is None:
        return

    try:
        inspector = inspect(engine)
        if "game_results" not in inspector.get_table_names():
            return

        existing = {c["name"] for c in inspector.get_columns("game_results")}
        ddl = {
            "average_pegging_diff": "DOUBLE PRECISION DEFAULT 0",
            "pegging_total": "INTEGER DEFAULT 0",
            "hand_total": "INTEGER DEFAULT 0",
            "crib_total": "INTEGER DEFAULT 0",
            "cut_total": "INTEGER DEFAULT 0",
            "pegging_high": "INTEGER DEFAULT 0",
            "hand_high": "INTEGER DEFAULT 0",
            "crib_high": "INTEGER DEFAULT 0",
        }

        with engine.begin() as conn:
            for col, col_type in ddl.items():
                if col in existing:
                    continue
                conn.execute(text(f"ALTER TABLE game_results ADD COLUMN {col} {col_type}"))
    except Exception as e:
        print(f"Warning: failed to ensure game_results columns: {e}")


def upsert_google_user(user_id: str, email: Optional[str], name: Optional[str], picture: Optional[str]) -> Optional[User]:
    """Create or update a user from verified Google payload."""
    db = get_db()
    if db is None:
        return None
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if user:
            user.email = email or user.email
            user.name = name or user.name
            user.picture = picture or user.picture
            user.updated_at = datetime.utcnow()
        else:
            user = User(id=user_id, email=email, name=name, picture=picture)
            db.add(user)
        db.commit()
        return user
    except Exception as e:
        db.rollback()
        print(f"Error upserting user: {e}")
        return None
    finally:
        db.close()


def get_ad_entitlement(user_id: Optional[str]) -> dict:
    """Return ad entitlement for a user. Defaults to show ads."""
    if not user_id or user_id == "not_signed_in":
        return {
            "user_id": user_id or "not_signed_in",
            "ad_free": False,
            "show_ads": True,
            "source": "anonymous",
        }

    db = get_db()
    if db is None:
        return {
            "user_id": user_id,
            "ad_free": False,
            "show_ads": True,
            "source": "db_unavailable",
        }

    try:
        user = db.query(User).filter(User.id == user_id).first()
        if user is None:
            return {
                "user_id": user_id,
                "ad_free": False,
                "show_ads": True,
                "source": "default_user_not_found",
            }
        return {
            "user_id": user_id,
            "ad_free": bool(user.ad_free),
            "show_ads": not bool(user.ad_free),
            "source": user.ad_status_source or "stored_user",
        }
    except Exception as e:
        print(f"Error getting ad entitlement: {e}")
        return {
            "user_id": user_id,
            "ad_free": False,
            "show_ads": True,
            "source": "error_default",
        }
    finally:
        db.close()


def set_ad_entitlement(user_id: str, ad_free: bool, source: str = "manual_test") -> bool:
    """Set ad entitlement for testing or future purchase fulfillment."""
    if not user_id or user_id == "not_signed_in":
        return False

    db = get_db()
    if db is None:
        return False

    try:
        user = db.query(User).filter(User.id == user_id).first()
        if user is None:
            user = User(id=user_id, ad_free=ad_free, ad_status_source=source)
            db.add(user)
        else:
            user.ad_free = ad_free
            user.ad_status_source = source
            user.updated_at = datetime.utcnow()
        db.commit()
        return True
    except Exception as e:
        db.rollback()
        print(f"Error setting ad entitlement: {e}")
        return False
    finally:
        db.close()



def get_db() -> Session | None:
    """Get database session. Returns None if no database configured."""
    if SessionLocal is None:
        return None
    db = SessionLocal()
    try:
        return db
    except Exception:
        db.close()
        return None


def record_match_result(
    user_id: Optional[str],
    opponent_id: str,
    won: bool,
    average_points_pegged: float = 0.0,
    average_pegging_diff: float = 0.0,
    average_hand_score: float = 0.0,
    average_crib_score: float = 0.0,
    pegging_total: int = 0,
    hand_total: int = 0,
    crib_total: int = 0,
    cut_total: int = 0,
    pegging_high: int = 0,
    hand_high: int = 0,
    crib_high: int = 0,
) -> bool:
    """
    Record a game result for a user.
    
    Args:
        user_id: User identifier (use "not_signed_in" for anonymous users, None to skip recording)
        opponent_id: Opponent type (e.g., 'linearb', 'myrmidon')
        won: True if user won, False if lost
        average_points_pegged: Average points pegged per round
        average_pegging_diff: User avg pegging minus computer avg pegging
        average_hand_score: Average score per hand played
        average_crib_score: Average crib score when user was dealer
        pegging_total: Total pegging points in the match
        hand_total: Total hand points in the match
        crib_total: Total crib points in the match
        cut_total: Total points from cut/nibs in the match
        pegging_high: Highest pegging points scored in a single round
        hand_high: Highest hand score in a single round
        crib_high: Highest crib score in a single round
        
    Returns:
        True if recorded successfully, False otherwise
    """
    # Don't track if user_id is explicitly None (skip tracking)
    if user_id is None:
        return False
    
    # Don't track if database is not configured
    db = get_db()
    if db is None:
        return False
    
    try:
        # Create new game result record
        record = GameResult(
            user_id=user_id,
            opponent_id=opponent_id,
            win=won,
            average_points_pegged=average_points_pegged,
            average_pegging_diff=average_pegging_diff,
            average_hand_score=average_hand_score,
            average_crib_score=average_crib_score,
            pegging_total=pegging_total,
            hand_total=hand_total,
            crib_total=crib_total,
            cut_total=cut_total,
            pegging_high=pegging_high,
            hand_high=hand_high,
            crib_high=crib_high,
        )
        db.add(record)
        db.commit()
        return True
        
    except Exception as e:
        db.rollback()
        print(f"Error recording game result: {e}")
        return False
        
    finally:
        db.close()


def get_user_stats(user_id: str) -> list:
    """
    Get game statistics for a user aggregated by opponent.
    
    Args:
        user_id: User identifier
        
    Returns:
        List of dicts with opponent stats, or empty list if no database
    """
    db = get_db()
    if db is None:
        return []
    
    try:
        records = db.query(GameResult).filter(GameResult.user_id == user_id).all()
        
        # Aggregate stats by opponent
        opponent_stats = {}
        for r in records:
            opp_id = r.opponent_id
            if opp_id not in opponent_stats:
                opponent_stats[opp_id] = {
                    "opponent_id": opp_id,
                    "wins": 0,
                    "losses": 0,
                    "total_games": 0,
                    "avg_points_pegged": 0.0,
                    "avg_pegging_diff": 0.0,
                    "avg_hand_score": 0.0,
                    "avg_crib_score": 0.0,
                    "avg_cut_score": 0.0,
                    "avg_pegging_total": 0.0,
                    "avg_hand_total": 0.0,
                    "avg_crib_total": 0.0,
                    "max_pegging_high": 0,
                    "max_hand_high": 0,
                    "max_crib_high": 0,
                }
            
            stats = opponent_stats[opp_id]
            if bool(r.win):
                stats["wins"] += 1
            else:
                stats["losses"] += 1
            stats["total_games"] += 1
            stats["avg_points_pegged"] += r.average_points_pegged
            stats["avg_pegging_diff"] += r.average_pegging_diff
            stats["avg_hand_score"] += r.average_hand_score
            stats["avg_crib_score"] += r.average_crib_score
            stats["avg_cut_score"] += r.cut_total
            stats["avg_pegging_total"] += r.pegging_total
            stats["avg_hand_total"] += r.hand_total
            stats["avg_crib_total"] += r.crib_total
            stats["max_pegging_high"] = max(stats["max_pegging_high"], r.pegging_high)
            stats["max_hand_high"] = max(stats["max_hand_high"], r.hand_high)
            stats["max_crib_high"] = max(stats["max_crib_high"], r.crib_high)
        
        # Calculate averages
        for stats in opponent_stats.values():
            total = stats["total_games"]
            if total > 0:
                stats["avg_points_pegged"] /= total
                stats["avg_pegging_diff"] /= total
                stats["avg_hand_score"] /= total
                stats["avg_crib_score"] /= total
                stats["avg_cut_score"] /= total
                stats["avg_pegging_total"] /= total
                stats["avg_hand_total"] /= total
                stats["avg_crib_total"] /= total
                stats["win_rate"] = stats["wins"] / total
        
        return list(opponent_stats.values())
        
    except Exception as e:
        print(f"Error getting user stats: {e}")
        return []
        
    finally:
        db.close()


def get_game_history(user_id: str, opponent_id: str | None = None, limit: int = 50) -> list:
    """
    Get individual game history for a user (useful for charting).
    
    Args:
        user_id: User identifier
        opponent_id: Filter by opponent type (optional)
        limit: Max number of games to return
        
    Returns:
        List of game records in chronological order
    """
    db = get_db()
    if db is None:
        return []
    
    try:
        query = db.query(GameResult).filter(GameResult.user_id == user_id)
        
        if opponent_id:
            query = query.filter(GameResult.opponent_id == opponent_id)
        
        records = query.order_by(GameResult.created_at.desc()).limit(limit).all()
        
        return [
            {
                "id": r.id,
                "opponent_id": r.opponent_id,
                "win": r.win,
                "average_points_pegged": r.average_points_pegged,
                "average_pegging_diff": r.average_pegging_diff,
                "average_hand_score": r.average_hand_score,
                "average_crib_score": r.average_crib_score,
                "pegging_total": r.pegging_total,
                "hand_total": r.hand_total,
                "crib_total": r.crib_total,
                "cut_total": r.cut_total,
                "pegging_high": r.pegging_high,
                "hand_high": r.hand_high,
                "crib_high": r.crib_high,
                "created_at": r.created_at.isoformat() if r.created_at is not None else None,
            }
            for r in records
        ]
        
    except Exception as e:
        print(f"Error getting game history: {e}")
        return []
        
    finally:
        db.close()

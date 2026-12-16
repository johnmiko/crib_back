"""FastAPI backend for Cribbage game using existing cribbagegame classes."""
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from typing import Dict, Optional, List, Literal, Any
from contextlib import asynccontextmanager
import uuid
import random

from cribbage.cribbageround import RoundHistory, PlayRecord
from cribbage.cribbagegame import CribbageGame, CribbageRound
from cribbage.players.base_player import BasePlayer
from cribbage.players.random_player import RandomPlayer
from cribbage.models import ActionType, GameStateResponse, PlayerAction, CardData
from cribbage.playingcards import Card, Deck
from crib_api.opponents import (
    get_opponent_strategy,
    list_opponent_types,
    get_opponent_description,
    get_opponent_name,
    OpponentStrategy,
)
from database import (
    init_db,
    record_match_result,
    get_user_stats,
    get_game_history as db_get_game_history,
    upsert_google_user,
    get_ad_entitlement,
    set_ad_entitlement,
)
import os
from google.oauth2 import id_token
from google.auth.transport import requests as google_requests
from pydantic import BaseModel
import logging
from logging.handlers import RotatingFileHandler

# Configure logging to write to file and console
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)
logger.propagate = False

# File handler with rotation (10MB max, keep 3 backups)
file_handler = RotatingFileHandler(
    'cribbage_game.log',
    maxBytes=10*1024*1024,
    backupCount=3
)
file_handler.setLevel(logging.DEBUG)
file_formatter = logging.Formatter(
    '%(asctime)s [%(levelname)8s] [%(name)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
file_handler.setFormatter(file_formatter)
logger.addHandler(file_handler)

# Console handler for important messages
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_formatter = logging.Formatter('%(levelname)s: %(message)s')
console_handler.setFormatter(console_formatter)
logger.addHandler(console_handler)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize and cleanup resources."""
    logger.info("Starting Cribbage backend server...")
    # Startup: Initialize database tables
    init_db()
    yield
    # Shutdown: cleanup if needed (none required currently)


app = FastAPI(lifespan=lifespan)

# Strict audience for Google ID token verification
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")

# Configure CORS - allow localhost for development and production domains
# Note: When allow_credentials=True, allow_origins cannot be ["*"]
# So we list development ports and production domains explicitly
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        # Local development (exact matches)
        "http://localhost:3000",
        "http://localhost",
        "https://localhost",
        "capacitor://localhost",
        "ionic://localhost",
        "http://localhost:5173",
        "http://localhost:5174",
        "http://localhost:8080",
        "http://localhost:8081",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:5174",
        "http://127.0.0.1:8080",
        "http://127.0.0.1:8081",
        # Specific production domains
        "https://crib-sigma.vercel.app",
    ],
    allow_origin_regex=r"https://.*\.(lovableproject\.com|lovable\.app|lovable\.dev|vercel\.app|up\.railway\.app)",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class AwaitingPlayerInput(Exception):
    """Raised when the game needs input from the human player."""
    def __init__(self, msg: str, cards: List[Card], n_cards: int):
        self.msg = msg
        self.cards = cards
        self.n_cards = n_cards
        super().__init__(msg)


class APIPlayer(BasePlayer):
    """Player that pauses game execution when input is needed."""
    
    def __init__(self, name: str):
        super().__init__(name)
        self.pending_selection: Optional[str] = None
    
    def set_selection(self, selection: str):
        """Set the selection from the API."""
        self.pending_selection = selection
    
    def get_input(self, msg: str, cards: List[Card], n_cards: int) -> str:
        """Get input - either from pending selection or raise exception to pause."""
        if self.pending_selection is not None:
            selection = self.pending_selection
            self.pending_selection = None
            return selection
        raise AwaitingPlayerInput(msg, cards, n_cards)
    
    def select_crib_cards(self, player_state, round_state):
        """Select cards for the crib."""
        hand = player_state.hand
        cards_selected = []
        while len(cards_selected) < 2:
            selection = self.get_input("Select 2 cards: ", hand, 2)
            indices = [int(s) for s in selection.split() if s.isdigit()]
            for idx in indices:
                if idx < 1 or idx > len(hand):
                    continue
                cards_selected.append(hand[idx - 1])
        return cards_selected
    
    def select_card_to_play(self, player_state, round_state):
        """Select a card to play."""
        hand = player_state.hand
        if not hand:
            return None
        selection = self.get_input("Select a card: ", hand, 1)
        if not selection.strip():
            return None
        indices = [int(s) for s in selection.split() if s.isdigit()]
        if indices:
            idx = indices[0]
            if 1 <= idx <= len(hand):
                return hand[idx - 1]
        return None


class StrategyPlayer(BasePlayer):
    """Player that uses an opponent strategy for decision-making."""
    
    def __init__(self, name: str, strategy: OpponentStrategy):
        super().__init__(name)
        self.strategy = strategy
    
    def select_crib_cards(self, player_state, round_state):
        # Delegate to strategy (which is actually a player with the new API)
        return self.strategy.select_crib_cards(player_state, round_state)
    
    def select_card_to_play(self, player_state, round_state):
        # Delegate to strategy (which is actually a player with the new API)
        return self.strategy.select_card_to_play(player_state, round_state)


def card_to_data(card: Card) -> CardData:
    """Convert a Card object to CardData."""
    # card.value should always be an int for valid cards
    value = card.value if card.value is not None else 0
    return CardData(
        rank=card.rank,
        suit=card.suit,
        value=value,
        symbol=str(card)
    )


def _get_table_value(table: List[Dict], start_idx: int = 0) -> int:
    """Calculate table value from list of {'player': p, 'card': c} dicts."""
    return sum(m['card'].get_value() for m in table[start_idx:])


class ResumableRound:
    """Wrapper around CribbageRound that can be paused and resumed."""
    
    def __init__(self, game, dealer, game_id: str = "unknown"):
        self.round = CribbageRound(game=game, dealer=dealer)
        self.game_id = game_id
        # Patch the get_table_value method to handle dict entries
        self.round.get_table_value = lambda start_idx: _get_table_value(self.round.table, start_idx)
        self.phase = 'start'
        self.active_players = None
        self.sequence_start_idx = 0
        # Optional overrides for deterministic starts
        self.overrides: Dict = {}
        # Track pegging scores for stats
        self.pegging_scores: Dict = {}  # {player: total_points}
        self.pegging_rounds_count = 0  # Number of scoring events
        # Track players who have said "go" in current sequence
        self.players_said_go: List = []
        self.game_winner = None
        self.win_reason: Optional[str] = None  # Track how the game was won
        self.history = RoundHistory()
        self.hands_were_scored = False  # Track if we actually scored hands (vs skipping due to pegging win)

    def _log(self, message: str) -> str:
        return f"[GAME {self.game_id}] {message}"
        
    def run(self):
        """Run the round until completion or until player input needed."""
        r = self.round
        
        if self.phase == 'start':
            r.setup_deal_phase()
            # Apply any deal/hand overrides for deterministic test sessions
            if self.overrides.get('hands'):
                # Build a set of (rank_name, suit_name) for removal from deck
                def _key(c: Card):
                    return (c.get_rank(), c.get_suit())
                remove_keys = set()
                for plist in self.overrides['hands'].values():
                    for c in plist:
                        remove_keys.add(_key(c))
                # Filter deck to remove overridden cards so no duplicates appear later
                r.deck.cards = [c for c in r.deck.cards if _key(c) not in remove_keys]
                # Overwrite hands
                r.hands = {p: list(self.overrides['hands'].get(p, r.hands[p])) for p in r.hands}
            self.phase = 'crib'
        
        if self.phase == 'crib':
            r.setup_crib_phase()
            logger.info(self._log(f"[CRIB] Starter card: {r.starter}, Dealer: {r.dealer.name}"))
            # Check for heels (nibs)
            winner = r.setup_starter_scoring()
            if winner is not None:
                self.game_winner = winner
                self.win_reason = f"{winner.name} won with nibs (Jack as starter card)!"
                logger.info(self._log(f"[GAME OVER] {self.win_reason}"))
                self.phase = 'complete'
                return
            self.active_players = [r.nondealer, r.dealer]
            self.phase = 'play'
            logger.info(self._log(f"[PLAY PHASE] Starting pegging. {r.nondealer.name} leads."))
        
        if self.phase == 'play':
            # Initialize active_players only on first entry to play phase
            if self.active_players is None:
                self.active_players = [r.nondealer, r.dealer]
            
            # If we're resuming with a pending human selection, ensure human acts first
            try:
                from app import APIPlayer as _APIPlayer  # local check without circular import issues
            except Exception:
                _APIPlayer = APIPlayer  # fallback when already in this module
            if self.active_players:
                # Prioritize APIPlayer with a pending selection so we don't let the computer sneak an extra turn
                def _priority(p):
                    if isinstance(p, _APIPlayer) and getattr(p, 'pending_selection', None) is not None:
                        return 0
                    return 1
                # Stable sort keeps other order but moves the human with pending selection to front
                self.active_players = sorted(self.active_players, key=_priority)

            # Note: self.players_said_go persists across run() calls to track go state
            any_player_has_at_least_1_card = any(len(hand) > 0 for hand in self.hands.values())
            for p in self.active_players:
                if p not in self.pegging_scores:
                    self.pegging_scores[p] = 0
            while any_player_has_at_least_1_card and self.game_winner is None:
                while any_player_has_at_least_1_card and self.game_winner is None:
                    # breakpoint()
                    players_to_check = list(self.active_players)
                    for p in players_to_check:
                        # Skip players who have already said "go" this sequence
                        if p in self.players_said_go:
                            logger.debug(f"[GO] {p} has already said go, skipping.")
                            continue
                        
                        # Debug current selection context
                        try:
                            seq_cards = ", ".join(str(m['card']) for m in r.table[self.sequence_start_idx:])
                        except Exception:
                            seq_cards = ""
                        # logger.debug(f"[PLAY] Next: {p} | seq=[{seq_cards}] | value={_get_table_value(r.table, self.sequence_start_idx)} | hand={r.hands.get(p.name, [])}")
                        
                        # Build state objects for the player
                        from cribbage.state import PlayerState, RoundState
                        
                        # Get table cards (extract just cards from table dicts)
                        table_cards = [m['card'] for m in r.table[self.sequence_start_idx:]]
                        all_played_cards = [m['card'] for m in r.table]
                        
                        player_state = PlayerState(
                            hand=r.hands[p.name],
                            score=r.game.board.get_score(p),
                            is_dealer=(p == r.dealer)
                        )
                        
                        round_state = RoundState(
                            starter_card=r.starter,
                            count=_get_table_value(r.table, self.sequence_start_idx),
                            table_cards=table_cards,
                            all_played_cards=all_played_cards,
                            crib=r.crib,
                            dealer_name=r.dealer.name
                        )
                        
                        card = p.select_card_to_play(player_state, round_state)  # May raise AwaitingPlayerInput
                        
                        if card is None or card.get_value() + _get_table_value(r.table, self.sequence_start_idx) > 31:
                            logger.debug(f"[GO] {p.name} cannot play or chose go (table_value={_get_table_value(r.table, self.sequence_start_idx)})")
                            # Record explicit non-scoring "go" so frontend can surface it in pegging phase.
                            r._record_non_scoring_event(p, "go", card=None, sequence_start_idx=self.sequence_start_idx)
                            self.players_said_go.append(p)
                            # self.active_players.remove(p)
                        else:
                            current_value = _get_table_value(r.table, self.sequence_start_idx)
                            new_value = current_value + card.get_value()
                            logger.info(self._log(f"[PLAY] {p.name} plays {card} (table: {current_value} -> {new_value})"))
                            r.table.append({'player': p, 'card': card})
                            if r.play_record is not None:
                                r.play_record.append(
                                    PlayRecord(
                                        description=f"{p.name}: Plays {card}",
                                        full_table=[m['card'] for m in r.table],
                                        active_table=[m['card'] for m in r.table[self.sequence_start_idx:]],
                                        table_count=_get_table_value(r.table, self.sequence_start_idx),
                                        player_name=p.name,
                                        card=card,
                                        hand=r.hands[p.name][:],
                                    )
                                )
                            if new_value == 31:
                                # Reaching 31 is worth 2 and immediately ends the current sequence.
                                self.pegging_scores[p] += 2
                                winner = r.game.board.peg(p, 2)
                                if r.play_record is not None:
                                    r.play_record.append(
                                        PlayRecord(
                                            description=f"{p.name}: 31 for 2",
                                            full_table=[m['card'] for m in r.table],
                                            active_table=[m['card'] for m in r.table[self.sequence_start_idx:]],
                                            table_count=_get_table_value(r.table, self.sequence_start_idx),
                                            player_name=p.name,
                                            card=None,
                                            hand=r.hands[p.name][:],
                                        )
                                    )
                                scores = r.game.board.get_scores()
                                logger.info(self._log(f"[SCORE] {p.name} scores 2 for reaching 31. Scores: {r.game.players[0].name}={scores[0]}, {r.game.players[1].name}={scores[1]}"))
                                r.hands[p.name].remove(card)
                                r.most_recent_player = p
                                # Clear go state and start a fresh sequence immediately.
                                self.players_said_go = []
                                self.sequence_start_idx = len(r.table)
                                if winner is not None:
                                    self.game_winner = winner
                                    self.win_reason = f"{winner.name} won by pegging (31)!"
                                    logger.info(self._log(f"[GAME OVER] {self.win_reason} Final scores: {r.game.players[0].name}={scores[0]}, {r.game.players[1].name}={scores[1]}"))
                                    break
                                continue
                            r.hands[p.name].remove(card)
                            r.most_recent_player = p  # Track last player for go/31 scoring
                            # if not r.hands[p.name]:
                            #     self.active_players.remove(p)                            
                            score, description = r._score_play(card_seq=[move['card'] for move in r.table[self.sequence_start_idx:]])
                            if score:
                                # Track pegging score                                
                                self.pegging_scores[p] += score
                                self.pegging_rounds_count += 1
                                winner = r.game.board.peg(p, score)
                                if r.play_record is not None:
                                    r.play_record.append(
                                        PlayRecord(
                                            description=f"{p.name}: {description}",
                                            full_table=[m['card'] for m in r.table],
                                            active_table=[m['card'] for m in r.table[self.sequence_start_idx:]],
                                            table_count=_get_table_value(r.table, self.sequence_start_idx),
                                            player_name=p.name,
                                            card=None,
                                            hand=r.hands[p.name][:],
                                        )
                                    )
                                scores = r.game.board.get_scores()
                                logger.info(self._log(f"[SCORE] {p.name} scores {score} points: {description}. Scores: {r.game.players[0].name}={scores[0]}, {r.game.players[1].name}={scores[1]}"))
                                if winner is not None:
                                    self.game_winner = winner
                                    self.win_reason = f"{winner.name} won by pegging ({description})!"
                                    logger.info(self._log(f"[GAME OVER] {self.win_reason} Final score: {r.game.board.get_scores()}"))
                                    break
                        
                        # Check if both players have said go
                        if self.game_winner is None:
                            if len(self.players_said_go) == 2:
                                logger.info(self._log("[GO] All players have said go. Awarding 1 point to last player."))
                                # Note: second parameter is table cards (list), not count (misleading param name in engine)
                                # go_or_31_reached returns a list and sets self.game_winner if someone wins
                                r.go_or_31_reached(self.players_said_go, [move['card'] for move in r.table[self.sequence_start_idx:]])
                                scores = r.game.board.get_scores()
                                logger.info(self._log(f"[GO] After awarding go point. Scores: {r.game.players[0].name}={scores[0]}, {r.game.players[1].name}={scores[1]}"))
                                if r.game_winner is not None:
                                    self.game_winner = r.game_winner
                                    self.win_reason = f"{r.game_winner.name} won by go!"
                                    logger.info(self._log(f"[GAME OVER] {self.win_reason} Final score: {r.game.board.get_scores()}"))
                                    break
                                # After go: player who said go FIRST leads next sequence                                
                                self.players_said_go = []
                                self.sequence_start_idx = len(r.table)
                                # Reset active players with first_to_say_go leading
                                self.active_players = [p for p in r.game.players if r.hands[p.name]]
                                logger.debug(f"[SEQUENCE] New sequence starting. Table reset.")
                            any_player_has_at_least_1_card = any(len(hand) > 0 for hand in self.hands.values())
                            if not any_player_has_at_least_1_card:                            
                                r.game.board.peg(p, 1)
                                scores = r.game.board.get_scores()
                                logger.info(self._log(f"[SCORE] {p.name} scores 1 for last card. Scores: {r.game.players[0].name}={scores[0]}, {r.game.players[1].name}={scores[1]}"))                  
                                self.history.score_after_pegging = [r.game.board.get_score(p) for p in r.game.players]
                                break
                
                # If active_players is empty but players still have cards, restart the sequence
                # if not self.active_players and sum([len(v) for v in r.hands.values()]):
                #     self.active_players = [p for p in r.game.players if r.hands[p.name]]
            
            # Capture scores after pegging phase, before hand counting
            # This ensures we always have pegging_scores available for the round summary
            if not self.history.score_after_pegging:
                self.history.score_after_pegging = [r.game.board.get_score(p) for p in r.game.players]
            
            # Always run full hand/crib scoring after pegging completes so the
            # frontend can show a complete end-of-round summary, even if someone
            # already reached 121 during pegging.
            self.phase = 'scoring'
            self.hands_were_scored = True
        
        if self.phase == 'scoring':
            logger.info(self._log(f"[SCORING PHASE] Counting hands. Non-dealer ({r.nondealer.name}) counts first."))
            
            # Score each phase separately to track win reason
            # Continue scoring all phases even if someone reaches 121
            # to show complete round summary before ending game
            
            # Non-dealer's hand
            winner = r.score_nondealer_hand()
            if winner is not None and self.game_winner is None:
                self.game_winner = winner
                scores = r.game.board.get_scores()
                self.win_reason = f"{winner.name} won by counting their hand (non-dealer)!"
                logger.info(self._log(f"[GAME OVER] {self.win_reason} Final scores: {r.game.players[0].name}={scores[0]}, {r.game.players[1].name}={scores[1]}"))
            
            # Dealer's hand
            winner = r.score_dealer_hand()
            if winner is not None and self.game_winner is None:
                self.game_winner = winner
                scores = r.game.board.get_scores()
                self.win_reason = f"{winner.name} won by counting their hand (dealer)!"
                logger.info(self._log(f"[GAME OVER] {self.win_reason} Final scores: {r.game.players[0].name}={scores[0]}, {r.game.players[1].name}={scores[1]}"))
            
            # Crib
            winner = r.score_crib()
            if winner is not None and self.game_winner is None:
                self.game_winner = winner
                scores = r.game.board.get_scores()
                self.win_reason = f"{winner.name} won by counting the crib!"
                logger.info(self._log(f"[GAME OVER] {self.win_reason} Final scores: {r.game.players[0].name}={scores[0]}, {r.game.players[1].name}={scores[1]}"))
            
            logger.info(self._log(f"[SCORING COMPLETE] Final scores: {r.game.board.get_scores()}"))
            self.phase = 'complete'
    
    @property
    def hands(self):
        return self.round.hands
    
    @property
    def table(self):
        return self.round.table
    
    @property
    def starter(self):
        return self.round.starter
    
    @property
    def dealer(self):
        return self.round.dealer


# Helper(s) to normalize player names for frontend
def _to_frontend_name(name_or_player) -> str:
    try:
        name = name_or_player if isinstance(name_or_player, str) else str(name_or_player)
    except Exception:
        name = str(name_or_player)
    name = name.lower()
    return "you" if name == "human" else name


def _map_scores_for_frontend(game: CribbageGame) -> Dict[str, int]:
    scores: Dict[str, int] = {}
    for p in game.players:
        scores[_to_frontend_name(p)] = game.board.get_score(p)
    return scores


def _format_play_event(description: str) -> str:
    """Format a play event description for frontend display.
    
    Converts player names and formats scoring messages.
    Example: "human: 15 for 2" -> "You scored 15 for 2"
    """
    if not description:
        return description
    
    # Split on first colon to separate player from action
    parts = description.split(":", 1)
    if len(parts) != 2:
        return description
    
    player_name = parts[0].strip().lower()
    action = parts[1].strip()
    
    # Convert player name
    if player_name == "human":
        player_display = "You"
    elif player_name == "computer":
        player_display = "Computer"
    else:
        player_display = player_name.capitalize()
    
    # "Go for 1" is clearer as-is, not "scored Go for 1"
    if action.lower().startswith("go for "):
        return f"{player_display} {action}"
    # Check if this is a scoring event (contains "for")
    if " for " in action.lower():
        return f"{player_display} scored {action}"
    # Check for "said go"
    elif action.lower() == "go":
        return f"{player_display} said go"
    # Check for plays card
    elif action.lower().startswith("plays "):
        card_part = action[6:]  # Remove "Plays "
        return f"{player_display} played {card_part}"
    else:
        return f"{player_display}: {action}"


class GameSession:
    """Manages a single game session with pause/resume capability."""
    
    def __init__(self, game_id: str, opponent_type: str = "random", user_id: Optional[str] = None, game_seed: Optional[int] = None):
        self.game_id = game_id
        self.opponent_type = opponent_type
        self.user_id = user_id  # Track user for match statistics
        self.human = APIPlayer("human")
        strategy = get_opponent_strategy(opponent_type)
        self.computer = StrategyPlayer("computer", strategy)
        # Generate a seed for the game for reproducibility
        self.game_seed = int(game_seed) if game_seed is not None else random.randint(0, 2**32 - 1)
        self._session_rng = random.Random(self.game_seed)
        # Don't copy players so we can modify their state (pending_selection)
        self.game = CribbageGame(players=[self.human, self.computer], copy_players=False, seed=self.game_seed, fast_mode=False)
        self.current_round: Optional[ResumableRound] = None
        self.waiting_for: Optional[ActionType] = None
        self.message: str = ""
        self.last_cards: List[Card] = []
        self.last_n_cards: int = 0
        self.game_over: bool = False
        self.round_num: int = self._session_rng.randint(0, 1)  # Deterministic initial dealer for seeded games
        self.match_recorded: bool = False  # Track if we've recorded stats
        # One-time overrides for next new round
        self.next_dealer_override: Optional[BasePlayer] = None
        self.next_round_overrides: Dict = {}
        # Last round summary for client pause
        self.last_round_summary: Optional[Dict] = None
        
        # Stats tracking for match history
        self.total_points_pegged_human = 0
        self.total_points_pegged_computer = 0
        self.total_rounds_completed = 0
        self.high_points_pegged_human = 0
        self.high_points_pegged_computer = 0
        self.total_hand_score_human = 0
        self.total_hand_score_computer = 0
        self.human_hands_count = 0
        self.computer_hands_count = 0
        self.high_hand_score_human = 0
        self.high_hand_score_computer = 0
        self.total_crib_score_human = 0
        self.total_crib_score_computer = 0
        self.human_dealer_count = 0
        self.computer_dealer_count = 0
        self.high_crib_score_human = 0
        self.high_crib_score_computer = 0
        self.total_cut_score_human = 0
        self.total_cut_score_computer = 0
        self.table_history = []
        self.pegging_scores = None  # Scores after pegging, before hand counting
        self.win_reason: Optional[str] = None  # Track how the game was won
        self.game_stats: Optional[Dict[str, Any]] = None  # Match stats for UI/DB
        
        logger.info(f"[GAME {self.game_id}] [NEW GAME] Started. Opponent: {opponent_type}, Seed: {self.game_seed}")
        
    def get_state(self) -> GameStateResponse:
        """Get current game state."""
        your_hand = []
        computer_hand = []
        table_cards = []        
        table_value = 0
        starter_card = None
        valid_indices = []
        
        if self.current_round:
            your_hand = [card_to_data(c) for c in self.current_round.hands.get(self.human.name, [])]
            computer_hand = [card_to_data(c) for c in self.current_round.hands.get(self.computer.name, [])]
            
            # Use the active sequence_start_idx to show only the current sequence
            sequence_start = getattr(self.current_round, 'sequence_start_idx', 0)
            
            # Table cards should only show the current sequence (cleared after go/31)
            table_cards = [card_to_data(m['card']) for m in self.current_round.table[sequence_start:]]
            
            if self.current_round.table:
                table_value = _get_table_value(self.current_round.table, sequence_start)

            
            if self.current_round.starter:
                starter_card = card_to_data(self.current_round.starter)
            
            # Calculate valid card indices
            if self.waiting_for == ActionType.SELECT_CARD_TO_PLAY:
                for i, card in enumerate(self.current_round.hands.get(self.human.name, [])):
                    if card.get_value() + table_value <= 31:
                        valid_indices.append(i)
            elif self.waiting_for == ActionType.SELECT_CRIB_CARDS:
                valid_indices = list(range(len(your_hand)))
        
        # Check for winner (only if game_over flag is set)
        # Note: Don't recalculate game_over here - it's set in submit_action after round summary
        winner = None
        if self.game_over:
            for p in self.game.players:
                if self.game.board.get_score(p) >= 121:
                    winner = _to_frontend_name(p)
                    break
        
        # Get dealer
        dealer = "none"
        if self.current_round and self.current_round.dealer:
            dealer = _to_frontend_name(self.current_round.dealer)
        if self.current_round:
            self.table_history = [card_to_data(m['card']) for m in self.current_round.table]
            # Convert score_after_pegging array to object matching frontend expectations
            # Check for None specifically, not truthiness (empty list [] is valid)
            if self.current_round.history.score_after_pegging is not None and len(self.current_round.history.score_after_pegging) > 0:
                scores_array = self.current_round.history.score_after_pegging
                self.pegging_scores = {
                    _to_frontend_name(self.game.players[0]): scores_array[0],
                    _to_frontend_name(self.game.players[1]): scores_array[1]
                }
        
        # Get most recent play events (last 3) for display
        recent_events = []
        if self.current_round and self.current_round.round.play_record:
            # Get last 3 events, reversed so most recent is first.
            for record in reversed(self.current_round.round.play_record[-3:]):
                formatted = _format_play_event(record.description)
                recent_events.append(formatted)
        
        # Scores mapped for frontend
        scores_dict = _map_scores_for_frontend(self.game)
        action_required = (
            ActionType.GAME_OVER
            if self.game_over
            else (self.waiting_for or ActionType.WAITING_FOR_COMPUTER)
        )

        game_state_response = GameStateResponse(
            game_id=self.game_id,
            game_seed=self.game_seed,
            action_required=action_required,
            message=self.message,
            your_hand=your_hand,
            computer_hand=computer_hand,
            computer_hand_count=len(computer_hand) if computer_hand else 0,
            table_cards=table_cards,
            table_history=self.table_history,
            scores=scores_dict,
            dealer=dealer,
            table_value=table_value,
            starter_card=starter_card,
            valid_card_indices=valid_indices,
            game_over=self.game_over,
            winner=winner,
            win_reason=self.win_reason,  # Include detailed win reason
            round_summary=self.last_round_summary,
            pegging_scores=self.pegging_scores if hasattr(self, 'pegging_scores') else None,
            recent_play_events=recent_events if recent_events else None,
            game_stats=self.game_stats,
        )
        logger.debug(f"game_state: {game_state_response}")
        return game_state_response        

    def start_new_round(self):
        """Start a new round."""
        if self.next_dealer_override is not None:
            dealer = self.next_dealer_override
            # Clear override after use
            self.next_dealer_override = None
        else:
            dealer = self.game.players[self.round_num % len(self.game.players)]
        logger.info(f"[GAME {self.game_id}] [NEW ROUND] Round {self.round_num + 1}. Dealer: {dealer.name}. Scores: {self.game.board.get_scores()}")
        self.current_round = ResumableRound(game=self.game, dealer=dealer, game_id=self.game_id)
        if self.next_round_overrides:
            self.current_round.overrides = self.next_round_overrides
            self.next_round_overrides = {}
        self.round_num += 1
    
    def calculate_game_stats(self) -> tuple[float, float, float]:
        """
        Calculate average stats for the completed game.
        Returns: (avg_points_pegged, avg_hand_score, avg_crib_score)
        """
        avg_points_pegged = 0.0
        avg_hand_score = 0.0
        avg_crib_score = 0.0
        
        # Average points pegged per hand (user preference)
        # Divide total pegging points by number of hands the human played
        if self.human_hands_count > 0:
            avg_points_pegged = self.total_points_pegged_human / self.human_hands_count
        
        # Average hand score
        if self.human_hands_count > 0:
            avg_hand_score = self.total_hand_score_human / self.human_hands_count
        
        # Average crib score (only when human was dealer)
        if self.human_dealer_count > 0:
            avg_crib_score = self.total_crib_score_human / self.human_dealer_count
        
        return avg_points_pegged, avg_hand_score, avg_crib_score

    def _build_game_stats(self) -> Dict[str, Any]:
        """Build per-match stats for both players for end-of-game UI."""
        your_pegging_avg = (
            self.total_points_pegged_human / self.total_rounds_completed
            if self.total_rounds_completed > 0 else 0.0
        )
        computer_pegging_avg = (
            self.total_points_pegged_computer / self.total_rounds_completed
            if self.total_rounds_completed > 0 else 0.0
        )
        your_hand_avg = (
            self.total_hand_score_human / self.human_hands_count
            if self.human_hands_count > 0 else 0.0
        )
        computer_hand_avg = (
            self.total_hand_score_computer / self.computer_hands_count
            if self.computer_hands_count > 0 else 0.0
        )
        your_crib_avg = (
            self.total_crib_score_human / self.human_dealer_count
            if self.human_dealer_count > 0 else 0.0
        )
        computer_crib_avg = (
            self.total_crib_score_computer / self.computer_dealer_count
            if self.computer_dealer_count > 0 else 0.0
        )
        avg_pegging_diff = your_pegging_avg - computer_pegging_avg

        return {
            "you": {
                "pegging_average": round(your_pegging_avg, 2),
                "pegging_high": self.high_points_pegged_human,
                "pegging_total": self.total_points_pegged_human,
                "hand_average": round(your_hand_avg, 2),
                "hand_high": self.high_hand_score_human,
                "hand_total": self.total_hand_score_human,
                "crib_average": round(your_crib_avg, 2),
                "crib_high": self.high_crib_score_human,
                "crib_total": self.total_crib_score_human,
                "cut_total": self.total_cut_score_human,
            },
            "computer": {
                "pegging_average": round(computer_pegging_avg, 2),
                "pegging_high": self.high_points_pegged_computer,
                "pegging_total": self.total_points_pegged_computer,
                "hand_average": round(computer_hand_avg, 2),
                "hand_high": self.high_hand_score_computer,
                "hand_total": self.total_hand_score_computer,
                "crib_average": round(computer_crib_avg, 2),
                "crib_high": self.high_crib_score_computer,
                "crib_total": self.total_crib_score_computer,
                "cut_total": self.total_cut_score_computer,
            },
            "rounds_played": self.total_rounds_completed,
            "avg_pegging_diff": round(avg_pegging_diff, 2),
        }
    
    def advance(self) -> GameStateResponse:
        """Advance the game until player input is needed."""
        try:
            # Start new round if needed
            if self.current_round is None:
                self.start_new_round()
            assert self.current_round is not None
            
            # Run the round (will pause if player input needed)
            self.current_round.run()
            
            # If we reach here without exception, round completed
            # Build round summary and pause for user acknowledgement
            r = self.current_round.round
            summary_hands: Dict[str, List[CardData]] = {}
            summary_points: Dict[str, int] = {}
            summary_breakdowns: Dict[str, List[Dict[str, Any]]] = {}
            self.total_rounds_completed += 1
            
            # Track pegging scores from this round
            if hasattr(self.current_round, "pegging_scores"):
                scores = getattr(self.current_round, "pegging_scores")
                human_pegging = scores[self.human] if self.human in scores else 0
                computer_pegging = scores[self.computer] if self.computer in scores else 0
                self.total_points_pegged_human += human_pegging
                self.total_points_pegged_computer += computer_pegging
                self.high_points_pegged_human = max(self.high_points_pegged_human, human_pegging)
                self.high_points_pegged_computer = max(self.high_points_pegged_computer, computer_pegging)

            # Only score hands and crib if hands were actually scored
            # (i.e., we didn't skip the scoring phase due to game ending during pegging)
            if self.current_round.hands_were_scored:
                # Hands with starter for scoring context
                for p in self.game.players:
                    base_hand_cards = r.player_hand_after_discard.get(p.name, [])
                    hand_cards = base_hand_cards + ([r.starter] if r.starter else [])
                    summary_hands[_to_frontend_name(p)] = [card_to_data(c) for c in hand_cards]
                    points, breakdown = r._score_hand_with_breakdown(hand_cards, is_crib=False)
                    summary_points[_to_frontend_name(p)] = points
                    summary_breakdowns[_to_frontend_name(p)] = breakdown
                    
                    # Track hand scores for stats
                    if p == self.human:
                        self.total_hand_score_human += points
                        self.human_hands_count += 1
                        self.high_hand_score_human = max(self.high_hand_score_human, points)
                    else:
                        self.total_hand_score_computer += points
                        self.computer_hands_count += 1
                        self.high_hand_score_computer = max(self.high_hand_score_computer, points)

                # Crib
                crib_cards = r.crib + ([r.starter] if r.starter else [])
                summary_hands['crib'] = [card_to_data(c) for c in crib_cards]
                crib_points, crib_breakdown = r._score_hand_with_breakdown(crib_cards, is_crib=True)
                summary_points['crib'] = crib_points
                summary_breakdowns['crib'] = crib_breakdown
                
                # Track crib scores for stats
                if r.dealer == self.human:
                    self.total_crib_score_human += crib_points
                    self.human_dealer_count += 1
                    self.high_crib_score_human = max(self.high_crib_score_human, crib_points)
                else:
                    self.total_crib_score_computer += crib_points
                    self.computer_dealer_count += 1
                    self.high_crib_score_computer = max(self.high_crib_score_computer, crib_points)
            else:
                # Game ended during pegging - don't score hands/crib
                # Show each player's post-discard hand (+ starter) for review.
                for p in self.game.players:
                    base_hand_cards = r.player_hand_after_discard.get(p.name, [])
                    hand_cards = base_hand_cards + ([r.starter] if r.starter else [])
                    summary_hands[_to_frontend_name(p)] = [card_to_data(c) for c in hand_cards]
                    summary_points[_to_frontend_name(p)] = 0
                    summary_breakdowns[_to_frontend_name(p)] = []
                
                # Show crib cards but no score
                crib_cards = r.crib + ([r.starter] if r.starter else [])
                summary_hands['crib'] = [card_to_data(c) for c in crib_cards]
                summary_points['crib'] = 0
                summary_breakdowns['crib'] = []

            # Track cut score (nibs/heels): dealer gets 2 when the starter is Jack.
            if r.starter and r.starter.rank == 'j':
                if r.dealer == self.human:
                    self.total_cut_score_human += 2
                else:
                    self.total_cut_score_computer += 2

            self.last_round_summary = {
                'hands': summary_hands,
                'points': summary_points,
                'breakdowns': summary_breakdowns,
            }
            self.game_stats = self._build_game_stats()

            # Check if game is over (someone reached 121)
            # Note: Don't set game_over yet - let user see round summary first
            winner_player = None
            for p in self.game.players:
                if self.game.board.get_score(p) >= 121:
                    winner_player = p
                    # Get win reason from current round if available
                    if self.current_round and self.current_round.win_reason:
                        self.win_reason = self.current_round.win_reason
                    else:
                        self.win_reason = f"{p.name} won by counting their hand/crib!"
                    logger.info(f"[GAME {self.game_id}] [GAME PENDING END] {self.win_reason} Will show after round summary. Final: {self.game.board.get_scores()}")
                    break
            
            # Always pause to show round summary first (even if game is ending)
            self.waiting_for = ActionType.ROUND_COMPLETE
            if winner_player:
                # Game is over - show who won in the message
                winner_name = _to_frontend_name(winner_player)
                if winner_name == 'you':
                    self.message = "You won! Review hands and start a new game."
                else:
                    self.message = "Computer won! Review hands and start a new game."
            else:
                self.message = "Round complete. Review hands and continue."
            return self.get_state()
            
        except AwaitingPlayerInput as e:
            # Game paused waiting for player input
            self.last_cards = e.cards
            self.last_n_cards = e.n_cards
            self.message = e.msg
            
            if e.n_cards == 2:
                self.waiting_for = ActionType.SELECT_CRIB_CARDS
            elif e.n_cards == 1:
                self.waiting_for = ActionType.SELECT_CARD_TO_PLAY
            
            return self.get_state()

    
    def submit_action(self, card_indices: List[int]) -> GameStateResponse:
        """Submit player action and continue game."""
        if self.waiting_for == ActionType.SELECT_CRIB_CARDS:
            if len(card_indices) != 2:
                raise HTTPException(status_code=400, detail="Must select exactly 2 cards for crib")
            # Convert 0-based indices to 1-based selection string
            selection = " ".join(str(i + 1) for i in sorted(card_indices))
        elif self.waiting_for == ActionType.SELECT_CARD_TO_PLAY:
            if len(card_indices) == 0:
                selection = ""  # Go
            elif len(card_indices) == 1:
                selection = str(card_indices[0] + 1)
            else:
                raise HTTPException(status_code=400, detail="Must select 0 or 1 card to play")
        elif self.waiting_for == ActionType.ROUND_COMPLETE:
            # User acknowledged round summary
            # Check if game ended during that round
            game_ended = False
            for p in self.game.players:
                if self.game.board.get_score(p) >= 121:
                    game_ended = True
                    self.game_over = True
                    # win_reason should already be set from when we detected the win
                    if not self.win_reason:
                        self.win_reason = f"{p.name} won!"
                    self.message = f"Game over! {self.win_reason}"
                    logger.info(f"[GAME {self.game_id}] [GAME OVER] {self.message} Final: {self.game.board.get_scores()}")
                    
                    # Record match result (only if not already recorded)
                    if not self.match_recorded:
                        won = (p == self.human)
                        avg_points_pegged, avg_hand_score, avg_crib_score = self.calculate_game_stats()
                        computer_avg_points_pegged = (
                            self.total_points_pegged_computer / self.total_rounds_completed
                            if self.total_rounds_completed > 0 else 0.0
                        )
                        avg_pegging_diff = avg_points_pegged - computer_avg_points_pegged
                        effective_user_id = self.user_id if self.user_id else "not_signed_in"
                        record_match_result(
                            effective_user_id,
                            self.opponent_type,
                            won,
                            average_points_pegged=avg_points_pegged,
                            average_pegging_diff=avg_pegging_diff,
                            average_hand_score=avg_hand_score,
                            average_crib_score=avg_crib_score,
                            pegging_total=self.total_points_pegged_human,
                            hand_total=self.total_hand_score_human,
                            crib_total=self.total_crib_score_human,
                            cut_total=self.total_cut_score_human,
                            pegging_high=self.high_points_pegged_human,
                            hand_high=self.high_hand_score_human,
                            crib_high=self.high_crib_score_human,
                        )
                        self.match_recorded = True
                    break
            
            if game_ended:
                # Game is over - return final state
                self.waiting_for = None
                return self.get_state()
            else:
                # Start next round
                self.waiting_for = None
                self.current_round = None
                self.last_round_summary = None
                return self.advance()
        else:
            raise HTTPException(status_code=400, detail="No action required")
        
        # Validate indices
        for idx in card_indices:
            if idx < 0 or idx >= len(self.last_cards):
                raise HTTPException(status_code=400, detail=f"Invalid card index: {idx}")
        
        # Set the selection and continue
        self.human.set_selection(selection)
        self.waiting_for = None
        return self.advance()


# Request model for creating a new game with optional overrides
class CreateGameRequest(BaseModel):
    dealer: Optional[Literal['human','computer','you','player']] = None
    preset: Optional[Literal['aces_twos_vs_threes_fours']] = None
    opponent_type: Optional[str] = "random"  # "random", "greedy", "defensive"
    user_id: Optional[str] = None  # Optional user ID for match statistics
    initial_scores: Optional[dict] = None  # {"human": 115, "computer": 115} for testing end game
    seed: Optional[int] = None
    # Future: explicit card lists like ["ace-hearts", "two-spades"], not used yet
    human_cards: Optional[List[str]] = None
    computer_cards: Optional[List[str]] = None


class GoogleAuthRequest(BaseModel):
    id_token: str


class SetAdEntitlementRequest(BaseModel):
    ad_free: bool
    source: Optional[str] = "manual_test"



def _make_card(rank_name: str, suit_name: str) -> Card:
    return Card(rank_name + suit_name)


def _generate_cards_for_ranks(ranks: List[str], n: int) -> List[Card]:
    suits = list(Deck.SUITS)  # hearts, diamonds, clubs, spades
    cards: List[Card] = []
    i = 0
    while len(cards) < n:
        rank = ranks[i % len(ranks)]
        suit = suits[i % len(suits)]
        cards.append(_make_card(rank, suit))
        i += 1
    return cards


# In-memory game storage
games: Dict[str, GameSession] = {}


@app.get("/healthcheck")
def healthcheck():
    """Health check endpoint."""
    return {"status": "ok"}

@app.post("/auth/google")
def auth_google(req: GoogleAuthRequest):
    """Verify Google ID token and upsert user; return stable user_id."""
    try:
        # Verify token with strict audience
        if not GOOGLE_CLIENT_ID:
            raise HTTPException(status_code=500, detail="GOOGLE_CLIENT_ID not configured on backend")
        request = google_requests.Request()
        payload = id_token.verify_oauth2_token(req.id_token, request, audience=GOOGLE_CLIENT_ID)
        # Extract user info
        user_id = payload.get("sub")
        email = payload.get("email")
        name = payload.get("name")
        picture = payload.get("picture")
        if not user_id:
            raise HTTPException(status_code=400, detail="Invalid Google token: missing sub")
        # Upsert user
        upsert_google_user(user_id, email, name, picture)
        return {"user_id": user_id, "email": email, "name": name, "picture": picture}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid Google token: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Auth error: {e}")


@app.get("/opponents")
def get_opponents():
    """Get list of available opponent types."""
    try:
        opponents = []
        for opponent_type in list_opponent_types():
            opponents.append({
                "id": opponent_type,
                "name": get_opponent_name(opponent_type),
                "description": get_opponent_description(opponent_type),
            })
        return {"opponents": opponents}
    except Exception as e:
        logger.exception("Failed to load opponents list")
        raise HTTPException(status_code=500, detail=f"Failed to load opponents: {e}")


@app.get("/game/new")
def just_post_new_game(): 
    # Frontend is currently sending a get response instead of post, need to investigate
    return create_game(None)

@app.post("/game/new")
def create_game(req: Optional[CreateGameRequest] = None) -> GameStateResponse:
    """Create a new game with optional deterministic setup."""
    game_id = str(uuid.uuid4())
    
    # Get opponent type and user_id from request or use defaults
    opponent_type = "random"
    user_id = None
    if req:
        if req.opponent_type:
            opponent_type = req.opponent_type
            # Validate opponent type
            if opponent_type not in list_opponent_types():
                raise HTTPException(status_code=400, detail=f"Invalid opponent_type. Must be one of: {list_opponent_types()}")
        if req.user_id:
            user_id = req.user_id
    
    session_seed = req.seed if req else None
    session = GameSession(game_id, opponent_type=opponent_type, user_id=user_id, game_seed=session_seed)

    # Set initial scores if specified
    if req and req.initial_scores:
        human_score = req.initial_scores.get("human", req.initial_scores.get("you", 0))
        computer_score = req.initial_scores.get("computer", 0)
        if human_score > 0:
            session.game.board.pegs["human"]['front'] = human_score
            session.game.board.pegs["human"]['rear'] = human_score
        if computer_score > 0:
            session.game.board.pegs["computer"]['front'] = computer_score
            session.game.board.pegs["computer"]['rear'] = computer_score

    # Configure dealer if specified
    if req and req.dealer:
        dealer_key = req.dealer.lower()
        if dealer_key in ("human", "you", "player"):
            session.next_dealer_override = session.human
        elif dealer_key == "computer":
            session.next_dealer_override = session.computer
        else:
            raise HTTPException(status_code=400, detail=f"Invalid dealer: {req.dealer}")

    # Configure preset hands if requested
    if req and req.preset:
        preset = req.preset
        if preset == 'aces_twos_vs_threes_fours':
            human_cards = _generate_cards_for_ranks(["ace", "two"], 6)
            computer_cards = _generate_cards_for_ranks(["three", "four"], 6)
            session.next_round_overrides = {
                'hands': {
                    session.human: human_cards,
                    session.computer: computer_cards,
                }
            }
        else:
            raise HTTPException(status_code=400, detail=f"Unknown preset: {preset}")

    games[game_id] = session
    return session.advance()


@app.get("/game/{game_id}")
def get_game(game_id: str) -> GameStateResponse:
    """Get current game state."""
    if game_id not in games:
        raise HTTPException(status_code=404, detail="Game not found")
    game_state = games[game_id].get_state()    
    return game_state


@app.post("/game/{game_id}/action")
def submit_action(game_id: str, action: PlayerAction) -> GameStateResponse:
    """Submit a player action."""
    if game_id not in games:
        raise HTTPException(status_code=404, detail="Game not found")
    return games[game_id].submit_action(action.card_indices)


@app.delete("/game/{game_id}")
def delete_game(game_id: str):
    """Delete a game."""
    if game_id not in games:
        raise HTTPException(status_code=404, detail="Game not found")
    del games[game_id]
    return {"status": "deleted"}


@app.get("/stats/{user_id}")
def get_stats(user_id: str):
    """Get aggregated match statistics for a user."""
    stats = get_user_stats(user_id)
    if not stats:
        return {"user_id": user_id, "stats": [], "overall": None}

    total_games = sum(int(s.get("total_games", 0)) for s in stats)
    wins = sum(int(s.get("wins", 0)) for s in stats)
    losses = sum(int(s.get("losses", 0)) for s in stats)
    weighted = lambda key: (
        sum(float(s.get(key, 0.0)) * int(s.get("total_games", 0)) for s in stats) / total_games
        if total_games > 0 else 0.0
    )

    overall = {
        "wins": wins,
        "losses": losses,
        "total_games": total_games,
        "win_rate": (wins / total_games) if total_games > 0 else 0.0,
        "avg_points_pegged": weighted("avg_points_pegged"),
        "avg_pegging_diff": weighted("avg_pegging_diff"),
        "avg_hand_score": weighted("avg_hand_score"),
        "avg_crib_score": weighted("avg_crib_score"),
        "avg_cut_score": weighted("avg_cut_score"),
        "avg_pegging_total": weighted("avg_pegging_total"),
        "avg_hand_total": weighted("avg_hand_total"),
        "avg_crib_total": weighted("avg_crib_total"),
        "max_pegging_high": max(int(s.get("max_pegging_high", 0)) for s in stats),
        "max_hand_high": max(int(s.get("max_hand_high", 0)) for s in stats),
        "max_crib_high": max(int(s.get("max_crib_high", 0)) for s in stats),
    }

    return {"user_id": user_id, "stats": stats, "overall": overall}


@app.get("/stats/{user_id}/history")
def get_game_history_endpoint(user_id: str, opponent_id: Optional[str] = None, limit: int = 50):
    """Get individual game history for a user (for charting/analysis)."""
    history = db_get_game_history(user_id, opponent_id=opponent_id, limit=limit)
    return {
        "user_id": user_id,
        "opponent_id": opponent_id,
        "games": history
    }


@app.get("/ads/entitlement/{user_id}")
def get_ads_entitlement(user_id: str):
    """Get whether a user should see ads."""
    return get_ad_entitlement(user_id)


@app.post("/ads/entitlement/{user_id}")
def set_ads_entitlement(user_id: str, req: SetAdEntitlementRequest):
    """Set ad entitlement for test flow validation (manual/admin use)."""
    ok = set_ad_entitlement(user_id=user_id, ad_free=req.ad_free, source=req.source or "manual_test")
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to update ad entitlement")
    return get_ad_entitlement(user_id)




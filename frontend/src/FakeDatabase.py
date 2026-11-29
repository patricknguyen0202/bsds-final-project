"""In-memory stand-in for the Directory API, used when the backend locality is 'fake'.

It enforces the same validation and raises the same exceptions as the real backend.
It also owns a FakeGameServer, so games created here can be played over the fake socket.
"""
import re
import string
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from BackendTypes import (
    FinalResults,
    GameCreated,
    GameGoneError,
    GameLookup,
    GameNotFinishedError,
    GameStatus,
    Health,
    LeaderboardEntry,
    NotFoundError,
    QuizPage,
    QuizSummary,
    Question,
    ValidationError,
)
from FakeGameServer import FakeGameServer, GameRegistration

PIN_LENGTH = 6
PIN_CHARS = string.ascii_uppercase + string.digits
PIN_PATTERN = re.compile(rf"^[{PIN_CHARS}]{{{PIN_LENGTH}}}$")
MAX_PLAYERS_LIMIT = 30000
FAKE_WS_URL = "ws://fake-game-server:8080/ws"
GONE_STATUSES = (GameStatus.ENDED, GameStatus.FAILED, GameStatus.EXPIRED)

QUIZ_TITLES = {
    "cs6650-week1": "Distributed Systems Basics",
    "cs6650-week2": "Consistency Models",
    "cs6650-week3": "Load Balancing",
}

# Short time limits keep simulated games quick to run. The spec allows 5-120 seconds.
QUESTION_BANK = {
    "cs6650-week1": [
        Question("Which property does a quorum read/write overlap guarantee?",
                 ("Atomicity", "Quorum intersection", "Durability", "Isolation"), 1, 6),
        Question("What does the 'P' in CAP stand for?",
                 ("Persistence", "Performance", "Partition tolerance", "Parallelism"), 2, 5),
        Question("Which component spreads incoming requests across servers?",
                 ("A load balancer", "A DNS cache", "A message broker", "A garbage collector"), 0, 5),
    ],
    "cs6650-week2": [
        Question("Which model guarantees all clients see writes in the same order?",
                 ("Eventual consistency", "Sequential consistency", "Causal consistency", "Read-your-writes"),
                 1, 6),
        Question("In eventual consistency, what happens when no new writes arrive?",
                 ("Replicas converge", "Replicas diverge", "Writes are rejected", "Reads block"), 0, 5),
    ],
    "cs6650-week3": [
        Question("Which algorithm sends each request to the server with the fewest connections?",
                 ("Round robin", "Least connections", "Random", "IP hash"), 1, 5),
        Question("What does a health check do in a load balancer?",
                 ("Encrypts traffic", "Removes unhealthy servers from rotation", "Caches responses",
                  "Counts users"), 1, 5),
    ],
}


class FakeDatabase:
    def __init__(self, ws_url=FAKE_WS_URL):
        """ws_url is the game-server address handed to hosts and players in new games."""
        self._ws_url = ws_url
        self._quizzes = {
            quiz_id: QuizSummary(quiz_id, QUIZ_TITLES[quiz_id], len(questions),
                                 questions[0].time_limit_sec)
            for quiz_id, questions in QUESTION_BANK.items()
        }
        self._games = {}    # pin -> GameCreated (its status is kept up to date)
        self._results = {}  # pin -> FinalResults, only for finished games
        self.game_server = FakeGameServer(on_status=self._set_status, on_results=self._set_results)
        self._seed_games()

    # ----- Quizzes -----

    def list_quizzes(self, limit=25, next_token=None):
        self._check_range("limit", limit, 1, 100)
        quizzes = list(self._quizzes.values())
        start = 0
        if next_token is not None:
            if not next_token.isdigit():
                raise ValidationError("nextToken is not valid")
            start = int(next_token)
        page = quizzes[start:start + limit]
        end = start + limit
        return QuizPage(page, str(end) if end < len(quizzes) else None)

    def get_quiz(self, quiz_id):
        return self._find_quiz(quiz_id)

    # ----- Games -----

    def create_game(self, quiz_id, max_players=1000):
        quiz = self._find_quiz(quiz_id)
        self._check_range("maxPlayers", max_players, 1, MAX_PLAYERS_LIMIT)
        game = GameCreated(
            pin=self._new_pin(),
            game_id=uuid.uuid4(),
            ws_url=self._ws_url,
            host_token=secrets.token_urlsafe(16),
            quiz_id=quiz_id,
            max_players=max_players,
            status=GameStatus.CREATED,
            claim_by=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        self._games[game.pin] = game
        self.game_server.register_game(GameRegistration(
            pin=game.pin,
            game_id=game.game_id,
            host_token=game.host_token,
            quiz_id=quiz_id,
            quiz_title=quiz.title,
            questions=list(QUESTION_BANK[quiz_id]),
            max_players=max_players,
        ))
        return game

    def get_game(self, pin):
        game = self._find_game(pin)
        if game.status in GONE_STATUSES:
            raise GameGoneError(f"Game {pin} is {game.status.value}", game.status.value)
        return GameLookup(
            pin=pin,
            ws_url=game.ws_url,
            status=game.status,
            joinable=game.status is GameStatus.LOBBY,
        )

    def get_game_results(self, pin, limit=10):
        self._check_range("limit", limit, 1, 100)
        game = self._find_game(pin)
        if game.status in (GameStatus.FAILED, GameStatus.EXPIRED):
            raise GameGoneError(f"Game {pin} is {game.status.value}", game.status.value)
        if game.status is not GameStatus.ENDED:
            raise GameNotFinishedError(f"Game {pin} is still {game.status.value}")
        results = self._results[pin]
        return FinalResults(
            pin=results.pin,
            game_id=results.game_id,
            quiz_id=results.quiz_id,
            ended_at=results.ended_at,
            player_count=results.player_count,
            leaderboard=results.leaderboard[:limit],
        )

    def health_check(self):
        active = sum(1 for g in self._games.values() if g.status not in GONE_STATUSES)
        return Health(
            status="ok",
            server_id="fake-server-0",
            version="fake",
            capacity=MAX_PLAYERS_LIMIT,
            reserved=0,
            connections=0,
            active_games=active,
            uptime_sec=0,
        )

    # ----- Callbacks from the game server -----

    def _set_status(self, pin, status):
        if pin in self._games:
            self._games[pin].status = status

    def _set_results(self, pin, results):
        self._results[pin] = results

    # ----- Helpers -----

    def _find_quiz(self, quiz_id):
        if not 1 <= len(quiz_id) <= 64:
            raise ValidationError("quizId must be 1-64 characters")
        if quiz_id not in self._quizzes:
            raise NotFoundError(f"Quiz {quiz_id} not found")
        return self._quizzes[quiz_id]

    def _find_game(self, pin):
        if not PIN_PATTERN.match(pin):
            raise ValidationError(f"PIN must be {PIN_LENGTH} uppercase letters or digits")
        if pin not in self._games:
            raise NotFoundError(f"Game {pin} not found")
        return self._games[pin]

    def _new_pin(self):
        while True:
            pin = "".join(secrets.choice(PIN_CHARS) for _ in range(PIN_LENGTH))
            if pin not in self._games:
                return pin

    @staticmethod
    def _check_range(name, value, low, high):
        if not isinstance(value, int) or not low <= value <= high:
            raise ValidationError(f"{name} must be between {low} and {high}")

    def _seed_games(self):
        """Add one finished game and one failed game so the read paths have data."""
        now = datetime.now(timezone.utc)
        ended_pin = "482193"
        self._games[ended_pin] = GameCreated(
            pin=ended_pin, game_id=uuid.uuid4(), ws_url=FAKE_WS_URL,
            host_token=secrets.token_urlsafe(16), quiz_id="cs6650-week1",
            max_players=1000, status=GameStatus.ENDED, claim_by=now - timedelta(hours=1),
        )
        self._results[ended_pin] = FinalResults(
            pin=ended_pin,
            game_id=self._games[ended_pin].game_id,
            quiz_id="cs6650-week1",
            ended_at=now - timedelta(minutes=30),
            player_count=3,
            leaderboard=[
                LeaderboardEntry(1, "speedy_sam", 2800),
                LeaderboardEntry(2, "quiz_queen", 2400),
                LeaderboardEntry(3, "the_.dot", 1900),
            ],
        )
        failed_pin = "410410"
        self._games[failed_pin] = GameCreated(
            pin=failed_pin, game_id=uuid.uuid4(), ws_url=FAKE_WS_URL,
            host_token=secrets.token_urlsafe(16), quiz_id="cs6650-week2",
            max_players=500, status=GameStatus.FAILED, claim_by=now - timedelta(hours=2),
        )

"""Python-native data types and exceptions shared by BackendRouter and FakeDatabase.

Callers only ever see these classes: no status codes, no raw JSON.
"""
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from uuid import UUID


class GameStatus(str, Enum):
    CREATED = "CREATED"
    LOBBY = "LOBBY"
    PLAYING = "PLAYING"
    ENDED = "ENDED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"


#////////////////////////////////
#       Exceptions
#////////////////////////////////

class BackendError(Exception):
    """Base class for every failure the backend reports. Catch this to handle any of them."""
    code = "INTERNAL"

    def __init__(self, message="", retry_after_sec=None):
        self.message = message or type(self).__name__
        self.retry_after_sec = retry_after_sec
        super().__init__(self.message)


class ValidationError(BackendError):
    code = "VALIDATION_ERROR"


class NotFoundError(BackendError):
    code = "NOT_FOUND"


class NoCapacityError(BackendError):
    code = "NO_CAPACITY"


class GameNotFinishedError(BackendError):
    code = "GAME_NOT_FINISHED"


class ThrottledError(BackendError):
    code = "THROTTLED"


class ServiceUnavailableError(BackendError):
    code = "SERVER_UNAVAILABLE"


class InternalError(BackendError):
    code = "INTERNAL"


class BackendUnreachableError(BackendError):
    code = "UNREACHABLE"


class GameGoneError(BackendError):
    """The game is over (ENDED, FAILED or EXPIRED) and can no longer be joined."""
    code = "GAME_GONE"

    def __init__(self, message="", game_status=None):
        super().__init__(message)
        self.game_status = game_status


class GameRejectedError(BackendError):
    """The game server rejected a WebSocket message. `code` is the spec's WsErrorCode."""

    def __init__(self, message="", code="INTERNAL", status=None):
        super().__init__(message)
        self.code = code
        self.status = status


ERROR_BY_CODE = {
    cls.code: cls
    for cls in (ValidationError, NotFoundError, NoCapacityError, GameNotFinishedError,
                ThrottledError, ServiceUnavailableError, InternalError, BackendUnreachableError)
}


#////////////////////////////////
#       Data types
#////////////////////////////////

@dataclass(frozen=True)
class Question:
    """A quiz question. Stored by the backend; never returned by the Directory API."""
    text: str
    options: tuple[str, ...]  # always four choices
    correct_index: int
    time_limit_sec: int


@dataclass(frozen=True)
class QuizSummary:
    quiz_id: str
    title: str
    question_count: int
    default_time_limit_sec: int | None = None

    @classmethod
    def from_json(cls, d):
        return cls(d["quizId"], d["title"], d["questionCount"], d.get("defaultTimeLimitSec"))


@dataclass(frozen=True)
class QuizPage:
    quizzes: list[QuizSummary]
    next_token: str | None = None

    @classmethod
    def from_json(cls, d):
        return cls([QuizSummary.from_json(q) for q in d["quizzes"]], d.get("nextToken"))


@dataclass
class GameCreated:
    pin: str
    game_id: UUID
    ws_url: str
    host_token: str
    quiz_id: str
    max_players: int
    status: GameStatus
    claim_by: datetime

    @classmethod
    def from_json(cls, d):
        return cls(
            pin=d["pin"],
            game_id=UUID(d["gameId"]),
            ws_url=d["wsUrl"],
            host_token=d["hostToken"],
            quiz_id=d["quizId"],
            max_players=d["maxPlayers"],
            status=GameStatus(d["status"]),
            claim_by=datetime.fromisoformat(d["claimBy"]),
        )


@dataclass(frozen=True)
class GameLookup:
    pin: str
    ws_url: str
    status: GameStatus
    joinable: bool

    @classmethod
    def from_json(cls, d):
        return cls(d["pin"], d["wsUrl"], GameStatus(d["status"]), d["joinable"])


@dataclass(frozen=True)
class LeaderboardEntry:
    rank: int
    username: str
    score: int

    @classmethod
    def from_json(cls, d):
        return cls(d["rank"], d["username"], d["score"])


@dataclass(frozen=True)
class FinalResults:
    pin: str
    game_id: UUID
    quiz_id: str
    ended_at: datetime
    player_count: int
    leaderboard: list[LeaderboardEntry]

    @classmethod
    def from_json(cls, d):
        return cls(
            pin=d["pin"],
            game_id=UUID(d["gameId"]),
            quiz_id=d["quizId"],
            ended_at=datetime.fromisoformat(d["endedAt"]),
            player_count=d["playerCount"],
            leaderboard=[LeaderboardEntry.from_json(e) for e in d["leaderboard"]],
        )


@dataclass(frozen=True)
class Health:
    status: str  # "ok", "starting" or "draining"
    server_id: str
    version: str
    capacity: int | None = None
    reserved: int | None = None
    connections: int | None = None
    active_games: int | None = None
    uptime_sec: int | None = None

    @classmethod
    def from_json(cls, d):
        return cls(
            status=d["status"],
            server_id=d["serverId"],
            version=d["version"],
            capacity=d.get("capacity"),
            reserved=d.get("reserved"),
            connections=d.get("connections"),
            active_games=d.get("activeGames"),
            uptime_sec=d.get("uptimeSec"),
        )

"""Single interface to the Kahoot-style backend.

Every API request is a method here. Arguments and return values are plain Python
(dataclasses, str, int, datetime, UUID). Failures are raised as BackendError
subclasses from BackendTypes, so callers never inspect status codes or JSON.

Locality:
  'fake'      -> data comes from FakeDatabase
  'localhost' -> HTTP to http://localhost:3000 (or base_url)
  'aws'       -> HTTP to base_url (required)

Random error injection works in every locality. With random_errors=True, each call
fails with probability error_percent (0-100). A failure is a server-style response
that a valid request can really get (throttling, server errors, no capacity), never
a validation or not-found error that the same request would not hit.

Retries: a call that fails with a transient error (throttled, no capacity, unavailable,
internal, unreachable) is retried up to max_retries times. The wait before each retry is:
  retry_delay_sec=None (default) -> the server's Retry-After, or DEFAULT_RETRY_DELAY_SEC if it sent none
  retry_delay_sec=<number>       -> that many seconds (0 retries immediately)
  random_retry_delay=True        -> the recommended delay above, +/- RANDOM_RETRY_JITTER
Injected errors are rolled again on every attempt, so retries can recover from them.
"""
import asyncio
import functools
import logging
import random
import time
from urllib.parse import quote

import requests

from BackendTypes import (
    BackendUnreachableError,
    ERROR_BY_CODE,
    FinalResults,
    GameCreated,
    GameGoneError,
    GameLookup,
    Health,
    InternalError,
    NoCapacityError,
    NotFoundError,
    QuizPage,
    QuizSummary,
    ServiceUnavailableError,
    ThrottledError,
    ValidationError,
)
from FakeDatabase import FakeDatabase
from GameConnection import open_websocket

logger = logging.getLogger(__name__)

LOCALITIES = ("fake", "localhost", "aws")
LOCALHOST_URL = "http://localhost:3000"
REQUEST_TIMEOUT_SEC = 5
DEFAULT_ERROR_PERCENT = 10.0
DEFAULT_MAX_RETRIES = 5
DEFAULT_RETRY_DELAY_SEC = 1.0  # used when no delay is set and the server sent no Retry-After
RANDOM_RETRY_JITTER = 0.2      # random delay is the recommended delay +/- 20%

# Fallback when an error response has no recognizable error code.
ERROR_BY_STATUS = {
    400: ValidationError,
    404: NotFoundError,
    429: ThrottledError,
    503: ServiceUnavailableError,
}

# Failures that random injection can return for each endpoint. Validation (400) and
# not-found (404) are left out: a valid request would not get them, so they would be misleading.
INJECTABLE_ERRORS = {
    "list_quizzes": [InternalError], #ThrottledError,
    "get_quiz": [InternalError], #ThrottledError,
    "create_game": [NoCapacityError, InternalError], #ThrottledError,
    "get_game": [InternalError], #ThrottledError,
    "get_game_results": [InternalError], #ThrottledError,
    "health_check": [InternalError], #ThrottledError,
    "open_game_socket": [ServiceUnavailableError],
}

INJECTED_MESSAGES = {
    ThrottledError: "Too many requests",
    InternalError: "Internal server error",
    NoCapacityError: "No game server has free slots. Capacity is starting; retry shortly.",
    ServiceUnavailableError: "Server is unavailable. Retry shortly.",
}

# These responses come with a Retry-After, as the spec describes.
RETRY_AFTER_ERRORS = (ThrottledError, NoCapacityError, ServiceUnavailableError)

# Failures worth retrying. Validation, not-found, and game-state errors would fail the same way again.
RETRYABLE_ERRORS = (ThrottledError, NoCapacityError, ServiceUnavailableError,
                    InternalError, BackendUnreachableError)


def _retried(endpoint):
    """Inject errors for an endpoint and retry transient failures. For regular methods."""
    def decorate(method):
        @functools.wraps(method)
        def wrapper(self, *args, **kwargs):
            attempt = 0
            while True:
                try:
                    self._maybe_inject(endpoint)
                    return method(self, *args, **kwargs)
                except RETRYABLE_ERRORS as exc:
                    if attempt >= self.max_retries:
                        raise
                    attempt += 1
                    delay = self._next_retry_delay(exc)
                    logger.debug("%s failed with %s; retry %d/%d in %.2fs",
                                 endpoint, exc.code, attempt, self.max_retries, delay)
                    time.sleep(delay)
        return wrapper
    return decorate


def _retried_async(endpoint):
    """Same as _retried, for coroutine methods."""
    def decorate(method):
        @functools.wraps(method)
        async def wrapper(self, *args, **kwargs):
            attempt = 0
            while True:
                try:
                    self._maybe_inject(endpoint)
                    return await method(self, *args, **kwargs)
                except RETRYABLE_ERRORS as exc:
                    if attempt >= self.max_retries:
                        raise
                    attempt += 1
                    delay = self._next_retry_delay(exc)
                    logger.debug("%s failed with %s; retry %d/%d in %.2fs",
                                 endpoint, exc.code, attempt, self.max_retries, delay)
                    await asyncio.sleep(delay)
        return wrapper
    return decorate


def add_error_injection_args(parser):
    """Add the error-injection options to an argparse parser."""
    group = parser.add_argument_group("error injection")
    group.add_argument("--random-errors", action="store_true",
                       help="make some backend calls fail with a server-style error")
    group.add_argument("--error-percent", type=float, default=None, metavar="PCT",
                       help=f"chance (0-100) that a call fails with --random-errors "
                            f"(default: {DEFAULT_ERROR_PERCENT:g})")


def error_injection_kwargs(parser, args):
    """Check the error-injection options and return them as BackendRouter keyword arguments.

    Calls parser.error() (exit code 2) for invalid combinations.
    """
    if args.error_percent is not None and not args.random_errors:
        parser.error("--error-percent requires --random-errors")
    percent = DEFAULT_ERROR_PERCENT if args.error_percent is None else args.error_percent
    if not 0 <= percent <= 100:
        parser.error("--error-percent must be between 0 and 100")
    return {"random_errors": args.random_errors, "error_percent": percent}


def add_retry_args(parser):
    """Add the retry options to an argparse parser."""
    group = parser.add_argument_group("retries")
    group.add_argument("--max-retries", type=int, default=DEFAULT_MAX_RETRIES, metavar="N",
                       help=f"retries for a failed backend call (default: {DEFAULT_MAX_RETRIES})")
    delay = group.add_mutually_exclusive_group()
    delay.add_argument("--delay-between-retries", type=float, default=None, metavar="SECONDS",
                       help="fixed wait between retries, ignoring Retry-After "
                            "(default: respect the server's Retry-After, or "
                            f"{DEFAULT_RETRY_DELAY_SEC:g}s if it sent none)")
    delay.add_argument("--random-retry-delay", action="store_true",
                       help="wait a random time within +/-20%% of the recommended delay "
                            "(Retry-After, or the default)")
    delay.add_argument("--disable-retry-delay", action="store_true",
                       help="retry immediately, with no wait")


def retry_kwargs(parser, args):
    """Check the retry options and return them as BackendRouter keyword arguments.

    Calls parser.error() (exit code 2) for invalid values.
    """
    if args.max_retries < 0:
        parser.error("--max-retries must be 0 or more")
    if args.delay_between_retries is not None and args.delay_between_retries < 0:
        parser.error("--delay-between-retries must be 0 or more")
    if args.disable_retry_delay:
        delay = 0.0
    else:
        delay = args.delay_between_retries  # None means respect Retry-After
    return {
        "max_retries": args.max_retries,
        "retry_delay_sec": delay,
        "random_retry_delay": args.random_retry_delay,
    }


class BackendRouter:
    def __init__(self, locality="fake", *, random_errors=False, error_percent=0.0,
                 max_retries=DEFAULT_MAX_RETRIES, retry_delay_sec=None,
                 random_retry_delay=False, base_url=None):
        if locality not in LOCALITIES:
            raise ValueError(f"Invalid locality {locality!r}. Must be one of {LOCALITIES}.")
        if not 0 <= error_percent <= 100:
            raise ValueError("error_percent must be between 0 and 100")
        if max_retries < 0 or (retry_delay_sec is not None and retry_delay_sec < 0):
            raise ValueError("max_retries and retry_delay_sec must be 0 or more")

        self.locality = locality
        self.random_errors = random_errors
        self.error_percent = error_percent
        self.max_retries = max_retries
        self.retry_delay_sec = retry_delay_sec
        self.random_retry_delay = random_retry_delay

        self._db = None
        self._base_url = None
        self._session = None
        if locality == "fake":
            self._db = FakeDatabase()
        else:
            if locality == "localhost":
                base_url = base_url or LOCALHOST_URL
            if not base_url:
                raise ValueError("The 'aws' locality requires base_url")
            self._base_url = base_url.rstrip("/")
            self._session = requests.Session()

    # ----- Directory API -----

    @_retried("list_quizzes")
    def list_quizzes(self, limit=25, next_token=None) -> QuizPage:
        if self._db:
            return self._db.list_quizzes(limit, next_token)
        params = {"limit": limit}
        if next_token is not None:
            params["nextToken"] = next_token
        return QuizPage.from_json(self._request("GET", "/quizzes", params=params))

    @_retried("get_quiz")
    def get_quiz(self, quiz_id: str) -> QuizSummary:
        if self._db:
            return self._db.get_quiz(quiz_id)
        return QuizSummary.from_json(self._request("GET", f"/quizzes/{quote(quiz_id, safe='')}"))

    @_retried("create_game")
    def create_game(self, quiz_id: str, max_players: int = 1000) -> GameCreated:
        if self._db:
            return self._db.create_game(quiz_id, max_players)
        body = {"quizId": quiz_id, "maxPlayers": max_players}
        return GameCreated.from_json(self._request("POST", "/games", json_body=body))

    @_retried("get_game")
    def get_game(self, pin: str) -> GameLookup:
        if self._db:
            return self._db.get_game(pin)
        return GameLookup.from_json(self._request("GET", f"/games/{pin}"))

    @_retried("get_game_results")
    def get_game_results(self, pin: str, limit: int = 10) -> FinalResults:
        if self._db:
            return self._db.get_game_results(pin, limit)
        return FinalResults.from_json(
            self._request("GET", f"/games/{pin}/results", params={"limit": limit})
        )

    # ----- Game server -----

    @_retried("health_check")
    def health_check(self) -> Health:
        if self._db:
            return self._db.health_check()
        return Health.from_json(self._request("GET", "/healthz"))

    # ----- Game socket -----

    @_retried_async("open_game_socket")
    async def open_game_socket(self, ws_url: str):
        """Open a GameConnection to the game server hosting a game.

        In 'fake' mode this is an in-memory connection to the FakeGameServer. ws_url is not dialed.
        """
        if self._db:
            return await self._db.game_server.connect()
        return await open_websocket(ws_url)

    # ----- Internals -----

    def _maybe_inject(self, endpoint):
        """Raise a server-style error for this call with probability error_percent."""
        if not self.random_errors or random.random() * 100 >= self.error_percent:
            return
        error_cls = random.choice(INJECTABLE_ERRORS[endpoint])
        retry_after = random.randint(1, 5) if error_cls in RETRY_AFTER_ERRORS else None
        logger.debug("Injecting %s into %s", error_cls.__name__, endpoint)
        raise error_cls(INJECTED_MESSAGES[error_cls], retry_after_sec=retry_after)

    def _next_retry_delay(self, exc):
        """Seconds to wait before retrying after `exc`."""
        if self.retry_delay_sec is not None and not self.random_retry_delay:
            return self.retry_delay_sec  # fixed, or 0 when disabled
        recommended = exc.retry_after_sec if exc.retry_after_sec is not None else DEFAULT_RETRY_DELAY_SEC
        if self.random_retry_delay:
            return recommended * random.uniform(1 - RANDOM_RETRY_JITTER, 1 + RANDOM_RETRY_JITTER)
        return recommended

    def _request(self, method, path, params=None, json_body=None):
        url = self._base_url + path
        logger.debug("%s %s params=%s body=%s", method, url, params, json_body)
        try:
            response = self._session.request(
                method, url, params=params, json=json_body, timeout=REQUEST_TIMEOUT_SEC
            )
        except requests.RequestException as exc:
            raise BackendUnreachableError(f"Could not reach backend at {url}: {exc}") from exc

        if 200 <= response.status_code < 300:
            return response.json()
        self._raise_for_response(response)

    @staticmethod
    def _raise_for_response(response):
        """Translate an HTTP error response into the matching BackendError."""
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}

        status = response.status_code
        message = body.get("message") or response.reason or f"HTTP {status}"

        retry_after = body.get("retryAfterSec")
        if retry_after is None and "Retry-After" in response.headers:
            try:
                retry_after = int(response.headers["Retry-After"])
            except ValueError:
                retry_after = None

        if status == 410:
            raise GameGoneError(message, body.get("status"))

        error_cls = ERROR_BY_CODE.get(body.get("error")) or ERROR_BY_STATUS.get(status, InternalError)
        raise error_cls(message, retry_after_sec=retry_after)

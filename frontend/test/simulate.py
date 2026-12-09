"""Play a simulated game: one host and N bot players.

Example:  python test/simulate.py --players 8 --quiz cs6650-week1
"""
import argparse
import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from BackendRouter import (  # noqa: E402
    BackendRouter,
    add_error_injection_args,
    add_retry_args,
    error_injection_kwargs,
    retry_kwargs,
)
from BackendTypes import BackendError
from GameSessions import run_simulation


def print_event(who, message):
    kind = message["type"]
    if who == "host" and kind == "host_results":
        print(f"[host] Q{message['q_index'] + 1} closed by {message['closed_by']}: "
              f"{message['answered']}/{message['player_count']} answered, "
              f"correct option was {message['correct_index']}")
    elif who == "host" and kind == "host_question":
        print(f"[host] Q{message['q_index'] + 1}: {message['text']}")
    elif kind == "error":
        print(f"[{who}] error {message.get('code')}: {message.get('message')}")


def summarize(outcome):
    if isinstance(outcome, BaseException):
        return f"FAILED: {type(outcome).__name__}: {outcome}"
    return f"{outcome.get('reason')}, players={outcome.get('player_count')}"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Simulate a Kahoot-style game")
    parser.add_argument("--players", type=int, default=5, help="number of bot players (default: 5)")
    parser.add_argument("--quiz", default="cs6650-week1", help="quiz id (default: cs6650-week1)")
    parser.add_argument("--locality", choices=["fake", "localhost", "aws"], default="fake")
    parser.add_argument("--base-url", default=None,
                        help="Directory API URL (required for aws unless DIRECTORY_URL is set)")
    parser.add_argument("--debug", action="store_true", help="show debug logging")
    parser.add_argument("--quiet", action="store_true", help="hide per-question output")
    add_error_injection_args(parser)
    add_retry_args(parser)
    args = parser.parse_args(argv)
    if args.locality == "aws":
        args.base_url = args.base_url or os.environ.get("DIRECTORY_URL")
        if not args.base_url:
            parser.error("--locality aws needs the Directory URL: pass --base-url or set DIRECTORY_URL")
    injection = error_injection_kwargs(parser, args)
    retries = retry_kwargs(parser, args)

    logging.basicConfig(level=logging.DEBUG if args.debug else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    backend = BackendRouter(args.locality, base_url=args.base_url, **injection, **retries)
    try:
        outcome = asyncio.run(run_simulation(
            backend, args.quiz, args.players,
            on_event=None if args.quiet else print_event,
        ))
    except BackendError as exc:
        print(f"Backend error: {exc}")
        return 1

    print("\nHost:", summarize(outcome["host"]))
    for name, result in outcome["players"].items():
        print(f"{name}:", summarize(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

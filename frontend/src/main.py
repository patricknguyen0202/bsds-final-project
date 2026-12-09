
import argparse
import asyncio
import logging
import os
import re
from random import random

from BackendRouter import (
    BackendRouter,
    add_error_injection_args,
    add_retry_args,
    error_injection_kwargs,
    retry_kwargs,
)
from BackendTypes import *
from GameConnection import SocketClosed
from GameProtocol import USERNAME_PATTERN
from GameSessions import HostSession, HumanClicker, PlayerSession, RandomClicker

logger = logging.getLogger(__name__)

#////////////////////////////////
#       Global variables
#////////////////////////////////
RANDOM_SELECTIONS = False  # Used to indicate that a random selection should be made
MAX_RETRIES = 5  # Maximum number of retries for backend calls

DELAY_BETWEEN_RETRIES = 1  # Delay in seconds between retries
MAX_PLAYERS = 1000  # Player slots reserved for each new game (the API allows 1-30000)
backend = None  # Global variable to hold the backend router instance


#////////////////////////////////
#       Utility Functions
#////////////////////////////////

#Sets up logging so gameplay isn't clogged by logs
def setup_logging(debug):
    """Configure the root logger. DEBUG messages show only when debug is on."""
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


# Prints a menu and gets valid input from the user, returns answer if selection is none
# If selection is a particular integer option (0 indexing) it will just return that option.
# If selection is a negative number, it will randomly choose an option
def print_option_menu(options, selection=None):
    if(RANDOM_SELECTIONS):
        if selection is None:
            selection = int(random() * len(options))
            logger.debug("Randomly selected option %d: %s", selection, options[selection])
        elif selection >= len(options):
            raise ValueError("Selection index out of range")
        return options[selection]

    print("Please select an option:")
    for i, option in enumerate(options):
        print(f"{i + 1}. {option}")

    while True:
        try:
            choice = int(input("Enter the number of your choice: ")) - 1
            if 0 <= choice < len(options):
                return options[choice]
            else:
                print("Invalid choice. Please try again.")
        except ValueError:
            print("Invalid input. Please enter a number.")


#Argument parsing function which is used for the CLI and enables testing modes
def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Kahoot-style game client")
    parser.add_argument(
        "--player-type",
        dest="player_type",
        choices=["player", "host"],
        default="player",
        help='Role of this client (default: "player").',
    )
    parser.add_argument(
        "--locality",
        choices=["fake", "localhost", "aws"],
        default="fake",
        help='Where the backend runs (default: "fake").',
    )
    parser.add_argument(
        "--base-url",
        dest="base_url",
        default=None,
        help="Directory API URL, e.g. https://abc123.execute-api.us-east-1.amazonaws.com "
             "(terraform -chdir=infra/directory output -raw directory_url). "
             "Required for --locality aws unless DIRECTORY_URL is set. "
             "For localhost it overrides http://localhost:3000.",
    )
    parser.add_argument(
        "--debug",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable debug output (default: on). Use --no-debug to disable.",
    )
    parser.add_argument(
        "--sim-clicks",
        dest="sim_clicks",
        action="store_true",
        default=False,
        help="Simulate clicking (default: off).",
    )
    add_error_injection_args(parser)
    add_retry_args(parser)
    args = parser.parse_args(argv)
    if args.locality == "aws":
        args.base_url = args.base_url or os.environ.get("DIRECTORY_URL")
        if not args.base_url:
            parser.error("--locality aws needs the Directory URL: pass --base-url or set DIRECTORY_URL")
    args.error_injection = error_injection_kwargs(parser, args)
    args.retry = retry_kwargs(parser, args)
    return args

#////////////////////////////////
#       Gameplay functions
#////////////////////////////////

#/////// HOST METHODS //////////

def select_quiz():
    #Get all of the quizzes from the backend to present to the user (the router retries failures)
    try:
        all_quizzes = backend.list_quizzes()
    except BackendError as e:
        logger.error("Failed to retrieve quizzes: %s", e)
        return None

    quizzes_list = [quiz.title for quiz in all_quizzes.quizzes]
    selection = print_option_menu(quizzes_list)

    # Get the selected quiz and its ID
    quizSummary = all_quizzes.quizzes[quizzes_list.index(selection)]
    quiz_id = quizSummary.quiz_id
    logger.debug("Selected quiz: %s (%s)", selection, quiz_id)

    return quiz_id

def create_game(quiz_id) -> GameCreated | None:
    """Create a game for the quiz with MAX_PLAYERS slots. Returns the GameCreated, or None on failure."""
    try:
        game = backend.create_game(quiz_id, MAX_PLAYERS)
    except BackendError as e:
        logger.error("Failed to create game: %s", e)
        return None

    logger.debug("Game created: PIN %s, room for %d players", game.pin, game.max_players)
    logger.debug("Host token: %s", game.host_token)
    logger.debug("Game %s on %s; host must claim it before %s", game.game_id, game.ws_url, game.claim_by)

    return game

def print_leaderboard(entries, title):
    print(title)
    for entry in entries:
        print(f"  {entry['rank']:>2}. {entry['username']:<20} {entry['score']}")


def render_final(final):
    """Print the end-of-game result. Players also see their own rank and score."""
    print(f"\nGame over ({final['reason'].lower()}).")
    if "your_rank" in final:
        print(f"You finished #{final['your_rank']} with {final['your_score']} points.")
    print_leaderboard(final["leaderboard"], "Final leaderboard")


_shown_player_count = None  # last lobby count printed, so the lobby is not reprinted every second


def render_host_event(who, message):
    """Print the host-facing game events the host needs to see."""
    global _shown_player_count
    kind = message["type"]
    if kind == "reconnecting":
        print(f"\nConnection lost. Reconnecting (attempt {message['attempt']} of {message['max_attempts']})...")
    elif kind == "reconnected":
        print("Reconnected to the game.")
    elif kind == "lobby" and message["player_count"] != _shown_player_count:
        _shown_player_count = message["player_count"]
        print(f"Players in lobby: {_shown_player_count}/{message['max_players']}")
    elif kind == "host_question":
        print(f"\nQuestion {message['q_index'] + 1}/{message['question_count']}: {message['text']}")
        for i, option in enumerate(message["options"]):
            print(f"  {i}. {option}")
    elif kind == "host_results":
        print(f"\nQuestion {message['q_index'] + 1} closed by {message['closed_by'].lower()}: "
              f"{message['answered']}/{message['player_count']} answered. "
              f"Correct option: {message['correct_index']}")
        print("Answers per option: " + ", ".join(f"{i}={n}" for i, n in enumerate(message["distribution"])))
        print_leaderboard(message["top5"], "Leaderboard (top 5)")


async def advance_after_results(message):
    """Keep the results and leaderboard on screen until the host presses Enter."""
    prompt = ("Press Enter to finish the game..." if message["is_last_question"]
              else "Press Enter for the next question...")
    await asyncio.to_thread(input, prompt)


async def run_host_game(game: GameCreated):
    """Claim the game, wait in the lobby until the host presses Enter, start it, and run it to the end."""
    conn = await backend.open_game_socket(game.ws_url)
    host = HostSession(conn, game.pin, game.host_token, on_event=render_host_event,
                       connect=lambda: backend.open_game_socket(game.ws_url))
    await host.claim()

    await host.wait_for_start()
    while True:
        try:
            await host.start()
            break
        except GameRejectedError as e:
            print(f"Cannot start the game yet: {e.message}")
            await host.wait_for_start()

    final = await host.run_questions(advance=advance_after_results)
    render_final(final)


def start_host_game(game: GameCreated):
    """Run the host side of a created game: claim it, wait for players, start it."""
    try:
        asyncio.run(run_host_game(game))
    except BackendError as e:
        logger.error("Host game ended with an error: %s", e)


def start_host():
    logger.debug("Starting game as host...")

    while True:
        selection = print_option_menu(["Start Game", "Exit"], selection=0)
        game = None

        if selection == "Start Game":
            logger.debug("Starting the game...")

            quiz_id = select_quiz()
            if quiz_id is None:
                logger.error("No quiz available; not starting a game.")
                break

            game = create_game(quiz_id)
            if game is None:
                logger.error("Failed to create game; not starting a game.")
                break

            print(f"############## Game created! ##############\nPIN: {game.pin}\n########### Players can join now. #########")
            start_host_game(game)
            
            

            #Remove the break to loop infinitely
            break
        elif selection == "Exit":
            logger.debug("Exiting the game...")
            break

#/////// PLAYER METHODS //////////

PIN_RE = re.compile(r"[0-9]{6}")
USERNAME_RE = re.compile(USERNAME_PATTERN)


async def ask_pin():
    """Prompt until the player types a valid 6-digit PIN. Returns it."""
    while True:
        pin = (await asyncio.to_thread(input, "Enter the 6-digit game PIN: ")).strip()
        if PIN_RE.fullmatch(pin):
            return pin
        print("A game PIN is 6 digits.")


async def ask_username():
    """Prompt until the player types a username the server accepts. Returns it."""
    while True:
        name = (await asyncio.to_thread(
            input, "Choose a username (1-20 letters, digits, spaces, or _ - .): ")).strip()
        if USERNAME_RE.fullmatch(name):
            return name
        print("That username is not allowed. Please try again.")


def render_player_event(who, message):
    """Print the player-facing game events."""
    kind = message["type"]
    if kind == "reconnecting":
        print(f"\nConnection lost. Reconnecting (attempt {message['attempt']} of {message['max_attempts']})...")
    elif kind == "reconnected":
        print("Reconnected to the game.")
    elif kind == "waiting_for_host":
        print("The host has not connected yet. Waiting for the host...")
    elif kind == "snapshot":
        rank = "-" if message["rank"] is None else message["rank"]
        print(f"Rejoined the game: phase {message['phase'].lower()}, score {message['score']}, rank {rank}.")
    elif kind == "question":
        print(f"\nQuestion {message['q_index'] + 1}/{message['question_count']} is open. "
              f"Choose 0-3 within {message['time_limit_ms'] / 1000:g} seconds. "
              "The options are on the host's screen.")
    elif kind == "results":
        if message["your_choice"] is None:
            verdict = "No answer."
        elif message["correct"]:
            verdict = "Correct!"
        else:
            verdict = "Wrong."
        print(f"{verdict} +{message['points']} points. Score {message['score']}, "
              f"rank {message['rank']} of {message['player_count']}.")
    elif kind == "error" and message.get("request_type") == "answer":
        print(f"Your answer was not accepted: {message.get('message')}")


async def join_game_flow(clicker):
    """Ask for a PIN and username, then join the game. Returns the joined PlayerSession, or None."""
    pin = await ask_pin()
    try:  # check the PIN before asking for a username
        await asyncio.to_thread(backend.get_game, pin)
    except BackendError as e:
        print(f"Could not join game {pin}: {e.message}")
        return None

    while True:
        username = await ask_username()
        player = PlayerSession(backend, pin, username, clicker=clicker, on_event=render_player_event)
        try:
            await player.join()
        except GameRejectedError as e:
            if e.code in ("USERNAME_TAKEN", "INVALID_USERNAME"):
                print(f"{e.message}. Try another name.")
                continue
            print(f"Could not join game {pin}: {e.message}")
            return None
        except BackendError as e:
            print(f"Could not join game {pin}: {e.message}")
            return None

        print(f"Joined game {pin} as {username}. Waiting for the host to start the game...")
        return player


async def play_as_player():
    """Join a game, then answer its questions until it ends. Returns True if a game was played."""
    clicker = RandomClicker() if RANDOM_SELECTIONS else HumanClicker()
    player = await join_game_flow(clicker)
    if player is None:
        return False
    render_final(await player.play())
    return True


def start_player():
    logger.debug("Starting game as player...")

    while True:
        selection = print_option_menu(["Join Game", "Exit"], selection=0)

        if selection == "Join Game":
            try:
                if asyncio.run(play_as_player()):
                    break
            except (BackendError, SocketClosed) as e:
                print(f"Lost the connection to the game: {e}")
                break
        elif selection == "Exit":
            logger.debug("Exiting the game...")
            break





if __name__ == "__main__":
    args = parse_args()

    #Set global variable for random selections based on command line argument
    RANDOM_SELECTIONS = args.sim_clicks
    # Initialize the backend router with the locality, error injection and retry settings
    backend = BackendRouter(args.locality, base_url=args.base_url, **args.error_injection, **args.retry)

    #Set up logging based on command line argument
    setup_logging(args.debug)
    logger.debug("Debug logging is enabled")
    logger.debug(
        "player_type=%s locality=%s debug=%s sim_clicks=%s",
        args.player_type, args.locality, args.debug, args.sim_clicks,
    )

    #Start the game
    if(args.player_type == "player"):
        start_player()
    elif(args.player_type == "host"):
        start_host()

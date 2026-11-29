"""Use only BackendRouter: list the quizzes, pick one at random, and make a game for it."""
import random
import re

from BackendRouter import BackendRouter


def test_random_quiz_becomes_a_game():
    backend = BackendRouter("localhost")

    quizzes = backend.list_quizzes().quizzes
    assert quizzes, "the backend returned no quizzes"

    quiz = random.choice(quizzes)
    game = backend.create_game(quiz.quiz_id)

    assert game.quiz_id == quiz.quiz_id
    assert re.fullmatch(r"[A-Z0-9]{6}", game.pin)
    assert game.status.value == "CREATED"
    assert game.max_players == 1000

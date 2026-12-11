"""Tests de la banque de cas et du moteur de jeu (sans HTTP).
Lancer : pytest backend"""

import json

import pytest

from backend.src.auth import AccountService
from backend.src.game import (
    MAX_LIVES,
    Forbidden,
    GameEngine,
    GameFinished,
    NotFound,
    load_bank,
)
from backend.src.storage import MemoryStore
from backend.tests.conftest import N_CASES


@pytest.fixture(name="engine")
def fixture_engine(bank_path):
    store = MemoryStore()
    return GameEngine(
        load_bank(bank_path), store, AccountService(store, "test"), seed=1
    )


def answer_of(engine, case):
    """Bonne réponse d'un cas (lue côté serveur, jamais envoyée au front)."""
    index = engine.store.get("cases", case["case_id"])["bank_index"]
    return engine.cases[index]["answer"]


def wrong_of(engine, case):
    good = answer_of(engine, case)
    return next(c for c in case["choices"] if c != good)


def test_bank_cases_are_playable(bank_path):
    with open(bank_path, encoding="utf-8") as f:
        cases = json.load(f)["cases"]
    assert len(cases) == N_CASES
    for case in cases:
        assert len(case["choices"]) == 4
        assert case["answer"] in case["choices"]
        assert len(case["symptoms"]) >= 2
        assert case["answer"] not in case["symptoms"]  # pas de réponse visible
        assert len(case["explanation"]["factors"]) <= 3
        # une explication « bonne réponse plutôt que X » par mauvais choix
        wrong = {c for c in case["choices"] if c != case["answer"]}
        assert set(case["explanations"]) == wrong
        for choice, expl in case["explanations"].items():
            assert expl["versus"] == choice
            assert all(f["present"] for f in expl["factors"])


def test_wrong_answer_gets_the_matching_explanation(engine):
    case = engine.new_case()
    wrong = wrong_of(engine, case)
    result = engine.answer(case["case_id"], wrong)
    assert not result["correct"]
    assert result["explanation"]["versus"] == wrong


def test_feedback_quotes_dataset_frequencies():
    from backend.src.game import build_feedback  # pylint: disable=C0415

    explanation = {
        "disease": "arthritis of the hip",
        "versus": "chronic pain disorder",
        "factors": [
            {
                "symptom": "hip stiffness",
                "present": True,
                "direction": "pour",
                "contribution": 10.2,
                "freq_disease": 0.51,
                "freq_versus": 0.0,
            }
        ],
    }
    text = build_feedback(False, explanation)
    assert "hip stiffness" in text and "51%" in text and "0%" in text


def test_answer_returns_medlineplus_sources(engine):
    case = engine.new_case()
    good, wrong = answer_of(engine, case), wrong_of(engine, case)
    result = engine.answer(case["case_id"], wrong)
    assert [s["disease"] for s in result["sources"]] == [good, wrong]
    assert all(s["url"].startswith("https://medlineplus.gov/") for s in result["sources"])


def test_llm_feedback_is_used_when_present(engine):
    case = engine.new_case()
    wrong = wrong_of(engine, case)
    bank_case = engine.cases[engine.store.get("cases", case["case_id"])["bank_index"]]
    bank_case["llm_feedback"] = {wrong: "Texte du LLM."}
    try:
        assert engine.answer(case["case_id"], wrong)["feedback"] == "Texte du LLM."
    finally:
        del bank_case["llm_feedback"]


def test_rag_prompt_and_generation_loop(bank_path):
    from ml.llm.generate_feedback import SheetRetriever, run  # pylint: disable=C0415

    with open(bank_path, encoding="utf-8") as f:
        bank = json.load(f)
    bank["cases"] = bank["cases"][:2]
    sheets = {
        d: {"topic": d.title(), "level": "précise",
            "summary": f"{d} is a condition.\nWhat causes {d}?\nMany things."}
        for d in ("flu", "migraine", "asthma", "gastritis", "depression", "angina")
    }
    prompts = []
    done = run(bank, SheetRetriever(sheets), lambda p, seed: prompts.append(p) or "OK.")
    assert done == 2 and len(prompts) == 8  # 4 réponses possibles par cas
    case = bank["cases"][0]
    assert set(case["llm_feedback"]) == {"correct", *case["explanations"]}
    assert case["llm_feedback"]["correct"] == f"Correct, it was {case['answer']}! OK."
    assert f"{case['answer']} is a condition." in prompts[0]  # passage récupéré
    assert run(bank, SheetRetriever(sheets), lambda p, seed: "X") == 0  # reprise


def test_generated_text_is_checked():
    from ml.llm.generate_feedback import validate  # pylint: disable=C0415

    ok = "In our data, it appears in 52% of cases versus 0%. It is common."
    assert validate(ok, {"52%", "0%"}) is None
    assert "inventé" in validate("It appears in 75% of cases.", {"52%"})
    assert validate("Your symptoms fit it.", set()) is not None
    assert validate("You picked flu, which is correct.", set()) is not None


def test_random_forest_is_still_explainable(rf_explainer):
    symptoms = ["s0", "s1", "s2"]
    disease = rf_explainer.predict_top_k(symptoms)[0]["disease"]
    result = rf_explainer.explain(symptoms, disease)
    assert result["disease"] == disease and len(result["factors"]) <= 3


def test_case_format_and_no_answer_leak(engine):
    case = engine.new_case()
    assert set(case) == {"case_id", "symptoms", "choices"}
    assert answer_of(engine, case) in case["choices"]


def test_case_can_only_be_played_once(engine):
    case = engine.new_case()
    engine.answer(case["case_id"], case["choices"][0])
    with pytest.raises(NotFound):
        engine.answer(case["case_id"], case["choices"][0])


def test_score_and_lives_are_kept_by_the_server(engine):
    game = engine.start_game()
    case = engine.new_case(game["game_id"])
    result = engine.answer(case["case_id"], answer_of(engine, case))
    assert result["correct"]
    assert result["game"]["score"] == result["points"] > 0
    assert result["game"]["lives"] == MAX_LIVES

    case = engine.new_case(game["game_id"])
    result = engine.answer(case["case_id"], wrong_of(engine, case))
    assert result["game"]["lives"] == MAX_LIVES - 1


def lose_game(engine, game_id, username=None):
    result = None
    for _ in range(MAX_LIVES):
        case = engine.new_case(game_id, username)
        result = engine.answer(case["case_id"], wrong_of(engine, case), username)
    return result


def test_game_over_after_three_mistakes(engine):
    game = engine.start_game()
    result = lose_game(engine, game["game_id"])
    assert result["game"]["game_over"] and result["game"]["lives"] == 0
    with pytest.raises(GameFinished):
        engine.new_case(game["game_id"])


def test_guest_score_is_not_ranked(engine):
    lose_game(engine, engine.start_game()["game_id"])
    assert not engine.leaderboard()


def test_player_score_is_ranked_and_saved(engine):
    engine.accounts.register("Nina", "motdepasse")
    game = engine.start_game("Nina")
    case = engine.new_case(game["game_id"], "Nina")
    engine.answer(case["case_id"], answer_of(engine, case), "Nina")
    lose_game(engine, game["game_id"], "Nina")

    board = engine.leaderboard()
    assert board[0]["username"] == "Nina" and board[0]["score"] > 0
    assert engine.history("Nina")[0]["cases"] == MAX_LIVES + 1
    profile = engine.accounts.profile("nina")
    assert profile["games_played"] == 1 and profile["best_score"] == board[0]["score"]


def test_leaderboard_keeps_best_score_per_player(engine):
    for name, score in [("a", 10), ("a", 30), ("b", 20)]:
        engine.store.insert(
            "scores",
            f"{name}{score}",
            {"username": name, "score": score, "cases": 1, "correct": 1,
             "finished_at": "2026-11-05T00:00:00+00:00"},
        )  # fmt: skip
    assert [(r["username"], r["score"]) for r in engine.leaderboard()] == [
        ("a", 30),
        ("b", 20),
    ]


def test_cannot_play_someone_elses_game(engine):
    game = engine.start_game("Nina")
    with pytest.raises(Forbidden):
        engine.new_case(game["game_id"], "Pirate")

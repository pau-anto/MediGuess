"""Fixtures communes : une petite banque de cas générée à partir d'un modèle
entraîné à la volée (pas besoin du vrai dataset ni du vrai modèle)."""

import numpy as np
import pandas as pd
import pytest
from sklearn.ensemble import RandomForestClassifier
from sklearn.naive_bayes import BernoulliNB

from ml.src.build_case_bank import build_bank, save_bank
from ml.src.explain import CaseExplainer

DISEASES = ["flu", "migraine", "asthma", "gastritis", "depression", "angina"]
N_CASES = 60
# Fiches MedlinePlus factices (une par maladie)
SOURCES = {
    d: {"topic": d.title(), "url": f"https://medlineplus.gov/{d}.html"} for d in DISEASES
}


def make_training_data():
    rng = np.random.default_rng(0)
    columns = [f"s{i}" for i in range(20)] + ["depression"]
    target = pd.Series(rng.choice(DISEASES, 600))
    features = pd.DataFrame(
        (rng.random((600, len(columns))) < 0.3).astype(np.uint8), columns=columns
    )
    # "depression" est à la fois symptôme et maladie : doit être masqué
    features.loc[target == "depression", "depression"] = 1
    return columns, features, target


@pytest.fixture(name="bank_path", scope="session")
def fixture_bank_path(tmp_path_factory):
    """Banque générée avec le modèle du jeu (Naive Bayes)."""
    columns, features, target = make_training_data()
    model = BernoulliNB(alpha=0.01).fit(features, target)
    explainer = CaseExplainer({"model": model, "symptom_columns": columns})
    cases = build_bank(explainer, features, target, n_cases=N_CASES, sources=SOURCES)
    return save_bank(cases, tmp_path_factory.mktemp("bank") / "bank.json", {})


@pytest.fixture(name="rf_explainer", scope="session")
def fixture_rf_explainer():
    """L'ancien modèle (--model rf) doit rester explicable."""
    columns, features, target = make_training_data()
    model = RandomForestClassifier(20, random_state=0).fit(features, target)
    return CaseExplainer({"model": model, "symptom_columns": columns})

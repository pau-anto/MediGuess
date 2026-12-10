"""Comparaison de modèles et recherche d'hyperparamètres pour MediGuess.

Deux étapes, lancées séparément car la 2e est longue :

1. ``--stage tune`` : grille de paramètres sur un sous-échantillon du train
   (60 000 lignes) évaluée sur un jeu de validation (20 000 lignes) tiré lui
   aussi du train. Le jeu de test n'est jamais touché à cette étape.
2. ``--stage final`` : réentraîne le meilleur réglage de chaque famille sur
   tout le train et l'évalue sur le test. Le split train/test est identique à
   celui de ml/notebooks/train_model.ipynb (20 %, stratifié, seed 42), donc
   les chiffres sont comparables à la baseline actuelle (top-1 = 0,773).

Métriques : top-1 et top-4 accuracy (top-4 = la bonne réponse est parmi les
4 choix proposés au joueur), log-loss (qualité des probabilités, qui comptent
pour les distracteurs et pour SHAP), temps d'entraînement, temps de
prédiction par cas, taille du modèle sur disque.

Usage (depuis la racine du repo) :
    python -m ml.src.compare_models --stage tune
    python -m ml.src.compare_models --stage final
    python -m ml.src.plot_model_comparison
"""

import argparse
import json
import os
import tempfile
import time
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import ExtraTreesClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import f1_score, log_loss, top_k_accuracy_score
from sklearn.model_selection import train_test_split
from sklearn.naive_bayes import BernoulliNB

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_PATH = REPO_ROOT / "data" / "cleaned_dataset.csv"
OUT_DIR = REPO_ROOT / "ml" / "results"
TARGET = "diseases"
SEED = 42
N_JOBS = 2
TUNE_TRAIN = 60_000
TUNE_VAL = 20_000
MAX_ROUNDS = 400  # boosting : plafond d'itérations, l'early stopping s'arrête avant
EARLY_STOP = 15


# ----------------------------------------------------------------------
# Grille testée. Chaque entrée : (famille, nom lisible, paramètres)
# ----------------------------------------------------------------------
GRID = [
    ("Naive Bayes", "NB alpha=0.001", {"alpha": 0.001}),
    ("Naive Bayes", "NB alpha=0.01", {"alpha": 0.01}),
    ("Naive Bayes", "NB alpha=0.1", {"alpha": 0.1}),
    ("Naive Bayes", "NB alpha=1", {"alpha": 1.0}),
    ("Régression logistique", "LogReg C=1", {"C": 1.0}),
    ("Régression logistique", "LogReg C=10", {"C": 10.0}),
    ("Random Forest", "RF 200 arbres, prof. 30, feuille 2 (actuel)",
     {"n_estimators": 200, "max_depth": 30, "min_samples_leaf": 2}),
    ("Random Forest", "RF 200 arbres, prof. 20, feuille 2",
     {"n_estimators": 200, "max_depth": 20, "min_samples_leaf": 2}),
    # Profondeur illimitée / 500 arbres : > 7 Go de RAM (chaque noeud stocke
    # 721 probabilités) -> testés avec moins d'arbres.
    ("Random Forest", "RF 50 arbres, prof. 30, feuille 2",
     {"n_estimators": 50, "max_depth": 30, "min_samples_leaf": 2}),
    ("Random Forest", "RF 50 arbres, prof. illimitée, feuille 2",
     {"n_estimators": 50, "max_depth": None, "min_samples_leaf": 2}),
    ("Random Forest", "RF 200 arbres, prof. 30, feuille 5",
     {"n_estimators": 200, "max_depth": 30, "min_samples_leaf": 5}),
    ("Random Forest", "RF 100 arbres, prof. 30, 30 % des symptômes",
     {"n_estimators": 100, "max_depth": 30, "min_samples_leaf": 2, "max_features": 0.3}),
    ("Extra Trees", "ET 50 arbres, prof. 30, feuille 2",
     {"n_estimators": 50, "max_depth": 30, "min_samples_leaf": 2}),
    # ET 50 arbres prof. illimitée : dépasse 7 Go de RAM -> non testable ici.
    ("XGBoost", "XGB prof. 4, lr 0.3",
     {"max_depth": 4, "learning_rate": 0.3}),
    ("XGBoost", "XGB prof. 6, lr 0.3",
     {"max_depth": 6, "learning_rate": 0.3}),
    ("XGBoost", "XGB prof. 8, lr 0.3",
     {"max_depth": 8, "learning_rate": 0.3}),
    ("XGBoost", "XGB prof. 6, lr 0.1",
     {"max_depth": 6, "learning_rate": 0.1}),
    ("XGBoost", "XGB prof. 6, lr 0.3, sous-échant. 0.8",
     {"max_depth": 6, "learning_rate": 0.3, "subsample": 0.8, "colsample_bytree": 0.8}),
    ("LightGBM", "LGBM 15 feuilles, lr 0.1",
     {"num_leaves": 15, "learning_rate": 0.1}),
    ("LightGBM", "LGBM 31 feuilles, lr 0.1",
     {"num_leaves": 31, "learning_rate": 0.1}),
    ("LightGBM", "LGBM 63 feuilles, lr 0.1",
     {"num_leaves": 63, "learning_rate": 0.1}),
]


def load_data():
    df = pd.read_csv(DATA_PATH)
    y_raw = df.pop(TARGET).values
    classes, y = np.unique(y_raw, return_inverse=True)
    X = df.values.astype(np.float32)
    idx = np.arange(len(y))
    train_idx, test_idx = train_test_split(
        idx, test_size=0.2, random_state=SEED, stratify=y
    )
    return X, y, classes, train_idx, test_idx


def make_model(family, params, n_classes):
    """Renvoie (modèle, kwargs de fit). Les boosters reçoivent le jeu
    d'évaluation pour l'early stopping, ajouté au moment du fit."""
    if family == "Naive Bayes":
        return BernoulliNB(**params)
    if family == "Régression logistique":
        return LogisticRegression(max_iter=300, n_jobs=N_JOBS, **params)
    if family == "Random Forest":
        return RandomForestClassifier(random_state=SEED, n_jobs=N_JOBS, **params)
    if family == "Extra Trees":
        return ExtraTreesClassifier(random_state=SEED, n_jobs=N_JOBS, **params)
    if family == "XGBoost":
        import xgboost as xgb

        p = {"n_estimators": MAX_ROUNDS, "early_stopping_rounds": EARLY_STOP, **params}
        return xgb.XGBClassifier(
            tree_method="hist", max_bin=2, n_jobs=N_JOBS, random_state=SEED,
            eval_metric="mlogloss", **p,
        )
    if family == "LightGBM":
        import lightgbm as lgb

        p = {"n_estimators": MAX_ROUNDS, **params}
        return lgb.LGBMClassifier(
            max_bin=2, n_jobs=N_JOBS, random_state=SEED, verbose=-1,
            min_child_samples=2, **p,
        )
    raise ValueError(family)


def model_size_mb(model):
    with tempfile.NamedTemporaryFile(suffix=".joblib", delete=False) as f:
        path = f.name
    try:
        joblib.dump(model, path)
        return os.path.getsize(path) / 1024**2
    finally:
        os.remove(path)


def full_proba(model, X, n_classes):
    """Probabilités sur les 721 classes, même si une classe absente du
    sous-échantillon d'entraînement manque dans model.classes_."""
    proba = model.predict_proba(X)
    if proba.shape[1] == n_classes:
        return proba
    out = np.zeros((len(X), n_classes), dtype=proba.dtype)
    out[:, model.classes_] = proba
    return out


def fit_and_score(family, name, params, X_tr, y_tr, X_ev, y_ev, n_classes, n_rounds=None):
    model = make_model(family, params, n_classes)
    fit_kwargs = {}
    curve = None
    if family == "XGBoost":
        if n_rounds is not None:  # étape finale : nb d'itérations fixé par le tuning
            model.set_params(n_estimators=n_rounds, early_stopping_rounds=None)
        else:
            fit_kwargs = {"eval_set": [(X_ev, y_ev)], "verbose": False}
    if family == "LightGBM":
        import lightgbm as lgb

        if n_rounds is not None:
            model.set_params(n_estimators=n_rounds)
        else:
            fit_kwargs = {
                "eval_set": [(X_ev, y_ev)],
                "callbacks": [lgb.early_stopping(EARLY_STOP, verbose=False)],
            }

    t0 = time.time()
    model.fit(X_tr, y_tr, **fit_kwargs)
    fit_s = time.time() - t0

    best_rounds = None
    if family == "XGBoost" and n_rounds is None:
        best_rounds = int(model.best_iteration) + 1
        curve = model.evals_result()["validation_0"]["mlogloss"]
    if family == "LightGBM" and n_rounds is None:
        best_rounds = int(model.best_iteration_)
        curve = model.evals_result_["valid_0"]["multi_logloss"]

    t0 = time.time()
    proba = full_proba(model, X_ev, n_classes)
    pred_ms = (time.time() - t0) / len(X_ev) * 1000
    pred = proba.argmax(1)
    labels = np.arange(n_classes)
    result = {
        "family": family,
        "name": name,
        "params": params,
        "top1": float((pred == y_ev).mean()),
        "top4": float(top_k_accuracy_score(y_ev, proba, k=4, labels=labels)),
        "f1_macro": float(f1_score(y_ev, pred, average="macro", labels=np.unique(y_ev))),
        "log_loss": float(log_loss(y_ev, np.clip(proba, 1e-15, 1), labels=labels)),
        "fit_s": round(fit_s, 1),
        "pred_ms_per_case": round(pred_ms, 4),
        "size_mb": round(model_size_mb(model), 1),
        "best_rounds": best_rounds or n_rounds,
    }
    return model, result, curve


def append_json(path, record):
    rows = json.loads(path.read_text()) if path.exists() else []
    rows = [r for r in rows if r["name"] != record["name"]]
    rows.append(record)
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=1))


def tuning_split(y, train_idx):
    """Sous-échantillon d'entraînement + validation, tirés du train.
    Chaque maladie a au moins 2 exemples dans le sous-échantillon : sinon
    XGBoost refuse (il veut voir les 721 classes) et le modèle ne pourrait
    jamais prédire une maladie rare présente en validation."""
    rng = np.random.default_rng(SEED)
    forced = []
    for c in np.unique(y[train_idx]):
        members = train_idx[y[train_idx] == c]
        forced.extend(rng.choice(members, size=min(2, len(members)), replace=False))
    forced = np.array(forced)
    rest = np.setdiff1d(train_idx, forced)
    # Tirage aléatoire simple (le stratifié échoue sur les maladies devenues
    # trop rares après le prélèvement ci-dessus) ; à 60k/20k lignes les
    # proportions restent quasi identiques.
    rest = rng.permutation(rest)
    n_extra = TUNE_TRAIN - len(forced)
    extra, ev = rest[:n_extra], rest[n_extra:n_extra + TUNE_VAL]
    return np.concatenate([forced, extra]), ev


def stage_tune(X, y, classes, train_idx, only=None):
    n_classes = len(classes)
    tr, ev = tuning_split(y, train_idx)
    out = OUT_DIR / "tuning_results.json"
    curves_path = OUT_DIR / "boosting_curves.json"
    done = {r["name"] for r in json.loads(out.read_text())} if out.exists() else set()
    for family, name, params in GRID:
        if name in done or (only and family not in only):
            continue
        print(f"[tune] {name} ...", flush=True)
        _, res, curve = fit_and_score(family, name, params, X[tr], y[tr], X[ev], y[ev], n_classes)
        print(f"   top1={res['top1']:.3f} top4={res['top4']:.3f} "
              f"logloss={res['log_loss']:.3f} fit={res['fit_s']}s size={res['size_mb']}Mo",
              flush=True)
        append_json(out, res)
        if curve is not None:
            curves = json.loads(curves_path.read_text()) if curves_path.exists() else {}
            curves[name] = curve
            curves_path.write_text(json.dumps(curves))


def stage_final(X, y, classes, train_idx, test_idx, families):
    n_classes = len(classes)
    tuning = pd.DataFrame(json.loads((OUT_DIR / "tuning_results.json").read_text()))
    out = OUT_DIR / "final_results.json"
    for family in families:
        if family == "Random Forest":
            # Le RF actuel a été entraîné sur exactement ce split : on reprend
            # ses métriques plutôt que de le réentraîner (~5,5 Go de RAM). Le
            # RF à profondeur illimitée, meilleur au tuning, dépasse la RAM
            # disponible sur le dataset complet.
            meta = json.loads((REPO_ROOT / "models" / "metadata.json").read_text())
            append_json(out, {
                "family": family, "name": "RF 200 arbres, prof. 30, feuille 2 (actuel)",
                "params": meta["params"], "top1": meta["metrics"]["top1_accuracy"],
                "top4": meta["metrics"]["top4_accuracy"], "f1_macro": None,
                "log_loss": None, "fit_s": meta["metrics"]["train_seconds"],
                "pred_ms_per_case": None, "size_mb": 5289.0, "best_rounds": None,
            })  # size_mb : random_forest_model.pkl (non compressé) = 5 289 Mo
            print("[final] Random Forest : métriques reprises de models/metadata.json")
            continue
        sub = tuning[tuning.family == family]
        best = sub.sort_values(["top1", "log_loss"], ascending=[False, True]).iloc[0]
        rounds = None
        if family in ("XGBoost", "LightGBM"):
            # Plus de données -> un peu plus d'itérations utiles
            rounds = int(best["best_rounds"] * 1.2)
        print(f"[final] {family} : {best['name']} (rounds={rounds}) ...", flush=True)
        model, res, _ = fit_and_score(family, best["name"], best["params"], X[train_idx],
                                      y[train_idx], X[test_idx], y[test_idx], n_classes,
                                      n_rounds=rounds)
        print(f"   top1={res['top1']:.3f} top4={res['top4']:.3f} "
              f"logloss={res['log_loss']:.3f} fit={res['fit_s']}s size={res['size_mb']}Mo",
              flush=True)
        append_json(out, res)
        joblib.dump({"model": model, "classes": classes, "result": res},
                    OUT_DIR / f"final_{family.replace(' ', '_').lower()}.joblib", compress=3)
        del model


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=["tune", "final"], required=True)
    parser.add_argument("--families", nargs="*", help="Restreindre à certaines familles")
    args = parser.parse_args()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    X, y, classes, train_idx, test_idx = load_data()
    print(f"{len(y)} lignes, {X.shape[1]} symptômes, {len(classes)} maladies", flush=True)
    if args.stage == "tune":
        stage_tune(X, y, classes, train_idx, args.families)
    else:
        families = args.families or ["Naive Bayes", "Random Forest", "XGBoost"]
        stage_final(X, y, classes, train_idx, test_idx, families)


if __name__ == "__main__":
    main()

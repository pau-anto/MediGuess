"""Prédiction + explication d'un cas clinique MediGuess.

Modèle Naive Bayes (défaut) : explication EXACTE, sans approximation
--------------------------------------------------------------------
Un Naive Bayes de Bernoulli score chaque maladie d par une somme :

    log P(d | symptômes) = log P(d) + somme_j log P(x_j | d) + constante

avec P(x_j = 1 | d) = fréquence du symptôme j chez les malades de d.
Pour comparer deux maladies d et r, la constante disparaît :

    log P(d|x) / P(r|x) = [log P(d) - log P(r)]                (base_value)
                        + somme_j [log P(x_j|d) - log P(x_j|r)]  (contributions)

Chaque terme de la somme est la contribution d'UN symptôme, et leur total
redonne exactement le score du modèle. C'est la valeur SHAP exacte de ce
modèle (additif en log-probabilité) : pas d'échantillonnage, pas
d'approximation, et c'est instantané (plus besoin de la librairie shap).

- contribution > 0 : le symptôme (présent OU absent) oriente vers d plutôt
  que vers r ;
- l'unité est le log-rapport de probabilités : +0,7 ~ « 2 fois plus
  probable », +2,3 ~ « 10 fois plus probable ».

Par défaut, r = le principal concurrent de d pour ce cas (la maladie la
plus probable après d). Pour expliquer une erreur du joueur, on passe
r = la maladie qu'il a choisie : « pourquoi A plutôt que B ».

Chaque facteur porte aussi les fréquences brutes (freq_disease,
freq_versus) : ce sont des faits vérifiables, que le feedback (et plus
tard le LLM) peut citer tels quels sans rien inventer.

Modèle Random Forest (--model rf) : SHAP mono-classe, comme avant
--------------------------------------------------------------------
Voir _RandomForestExplainer plus bas.

Usage :
    from ml.src.explain import CaseExplainer
    explainer = CaseExplainer()                          # charge l'artefact
    explainer.predict_top_k(["fever", "cough"])         # 4 choix du jeu
    explainer.explain(["fever", "cough"], "flu")        # flu vs concurrent
    explainer.explain(["fever", "cough"], "flu", versus="pneumonia")
"""

from collections import OrderedDict

import numpy as np
import pandas as pd

from ml.src.train import load_artifact

TOP_K = 4
TOP_FACTORS = 3
CACHE_SIZE = 32  # Random Forest : explainers mono-classe gardés en mémoire


class CaseExplainer:
    def __init__(self, artifact=None):
        artifact = artifact if artifact is not None else load_artifact()
        self.model = artifact["model"]
        self.symptom_columns = artifact["symptom_columns"]
        self.classes = list(self.model.classes_)
        self._class_index = {c: i for i, c in enumerate(self.classes)}
        self._symptom_set = set(self.symptom_columns)
        self.is_naive_bayes = hasattr(self.model, "feature_log_prob_")
        if self.is_naive_bayes:
            # log P(symptôme présent | maladie) et log P(absent | maladie)
            self._log_present = self.model.feature_log_prob_
            self._log_absent = np.log1p(-np.exp(self._log_present))
            self._log_prior = self.model.class_log_prior_
        else:
            self._rf = _RandomForestExplainer(self.model)

    # ------------------------------------------------------------------
    # Entrée
    # ------------------------------------------------------------------
    def to_vector(self, symptoms):
        """Liste de noms de symptômes présents -> DataFrame 1 ligne (0/1)."""
        unknown = [s for s in symptoms if s not in self._symptom_set]
        if unknown:
            raise ValueError(f"Symptômes inconnus du modèle : {unknown}")
        row = pd.DataFrame(
            np.zeros((1, len(self.symptom_columns)), dtype=np.uint8),
            columns=self.symptom_columns,
        )
        row.loc[0, list(symptoms)] = 1
        return row

    def _index(self, disease):
        if disease not in self._class_index:
            raise ValueError(f"Maladie inconnue du modèle : {disease}")
        return self._class_index[disease]

    # ------------------------------------------------------------------
    # Prédiction
    # ------------------------------------------------------------------
    def predict_proba(self, symptoms):
        return self.model.predict_proba(self.to_vector(symptoms))[0]

    def predict_top_k(self, symptoms, k=TOP_K):
        """Les k maladies les plus probables, triées, avec leur proba."""
        proba = self.predict_proba(symptoms)
        best = np.argsort(proba)[::-1][:k]
        return [
            {"disease": self.classes[i], "probability": round(float(proba[i]), 4)}
            for i in best
        ]

    # ------------------------------------------------------------------
    # Explication
    # ------------------------------------------------------------------
    def explain(self, symptoms, disease, versus=None, n_factors=TOP_FACTORS):
        """Top n facteurs qui orientent le modèle vers `disease`.

        Naive Bayes : comparaison avec `versus` (par défaut le principal
        concurrent). Random Forest : SHAP sur la proba de `disease`
        (`versus` ignoré).

        Chaque facteur indique si le symptôme est présent ou absent du cas :
        l'absence d'un symptôme attendu est aussi une information clinique.
        """
        if not self.is_naive_bayes:
            return self._rf.explain(self, symptoms, disease, n_factors)

        x = self.to_vector(symptoms).to_numpy()[0].astype(bool)
        proba = self.predict_proba(symptoms)
        d = self._index(disease)
        if versus is None:
            ranked = np.argsort(proba)[::-1]
            r = int(ranked[0] if ranked[0] != d else ranked[1])
        else:
            r = self._index(versus)

        # Log-vraisemblance de chaque symptôme (présent ou absent) pour d et r
        loglik_d = np.where(x, self._log_present[d], self._log_absent[d])
        loglik_r = np.where(x, self._log_present[r], self._log_absent[r])
        contributions = loglik_d - loglik_r
        base_value = float(self._log_prior[d] - self._log_prior[r])

        freq_d = np.exp(self._log_present[d])
        freq_r = np.exp(self._log_present[r])

        def top(mask, n):
            idx = np.flatnonzero(mask & (contributions != 0))
            idx = idx[np.argsort(np.abs(contributions[idx]))[::-1][:n]]
            return [
                {
                    "symptom": self.symptom_columns[i],
                    "present": bool(x[i]),
                    "contribution": round(float(contributions[i]), 4),
                    "direction": "pour" if contributions[i] > 0 else "contre",
                    # part des malades de chaque maladie qui ont ce symptôme
                    "freq_disease": round(float(freq_d[i]), 3),
                    "freq_versus": round(float(freq_r[i]), 3),
                }
                for i in idx
            ]

        # Le joueur ne voit que les symptômes présents : ce sont eux qu'on
        # affiche. Les absences les plus parlantes (« un symptôme typique de
        # B manque ») sont gardées à part pour le feedback / le LLM.
        factors = top(x, n_factors)
        absent_clues = top(~x, 2)
        return {
            "disease": disease,
            "versus": self.classes[r],
            "probability": round(float(proba[d]), 4),
            "versus_probability": round(float(proba[r]), 4),
            # base_value + somme(toutes les contributions)
            #   = log( P(disease | cas) / P(versus | cas) )
            "base_value": round(base_value, 4),
            "log_odds": round(base_value + float(contributions.sum()), 4),
            "factors": factors,
            "absent_clues": absent_clues,
        }


class _RandomForestExplainer:
    """SHAP mono-classe pour le Random Forest (ancien modèle, --model rf).

    Pourquoi ne pas appeler directement shap.TreeExplainer(model) ?
    Avec 721 maladies, SHAP recopie les probabilités des 721 classes pour
    chaque noeud de chaque arbre : plusieurs Go de RAM. On construit donc,
    à la demande, un explainer qui n'extrait des arbres que la proba de la
    maladie visée : résultat identique, fraction de la mémoire."""

    def __init__(self, model):
        self.model = model
        self._cache = OrderedDict()

    def _explainer_for(self, disease_idx):
        import shap  # pylint: disable=import-outside-toplevel

        if disease_idx in self._cache:
            self._cache.move_to_end(disease_idx)
            return self._cache[disease_idx]
        n_trees = len(self.model.estimators_)
        trees = []
        for estimator in self.model.estimators_:
            tree = estimator.tree_
            # predict_proba d'une forêt = moyenne des arbres -> / n_trees
            values = tree.value[:, 0, disease_idx].astype(np.float64) / n_trees
            trees.append(
                {
                    "children_left": tree.children_left.copy(),
                    "children_right": tree.children_right.copy(),
                    "children_default": tree.children_left.copy(),
                    "features": tree.feature.copy(),
                    "thresholds": tree.threshold.astype(np.float64),
                    "values": values.reshape(-1, 1),
                    "node_sample_weight": tree.weighted_n_node_samples.astype(
                        np.float64
                    ),
                }
            )
        explainer = shap.TreeExplainer({"trees": trees})
        self._cache[disease_idx] = explainer
        if len(self._cache) > CACHE_SIZE:
            self._cache.popitem(last=False)
        return explainer

    def explain(self, case_explainer, symptoms, disease, n_factors):
        vector = case_explainer.to_vector(symptoms)
        explainer = self._explainer_for(case_explainer._index(disease))
        contributions = np.asarray(explainer.shap_values(vector.values)).reshape(-1)
        order = np.argsort(np.abs(contributions))[::-1][:n_factors]
        factors = [
            {
                "symptom": case_explainer.symptom_columns[i],
                "present": bool(vector.iat[0, i]),
                "contribution": round(float(contributions[i]), 4),
                "direction": "pour" if contributions[i] > 0 else "contre",
            }
            for i in order
            if contributions[i] != 0
        ]
        base_value = float(np.ravel(explainer.expected_value)[0])
        return {
            "disease": disease,
            # base_value + somme des contributions = proba donnée par le modèle
            "probability": round(base_value + float(contributions.sum()), 4),
            "base_value": round(base_value, 4),
            "factors": factors,
        }


def demo():
    """Tire un cas au hasard dans le dataset et affiche ce que verrait le jeu."""
    # Import local : la démo seule a besoin du dataset, pas l'API.
    from ml.src.train import DATA_PATH, TARGET_COLUMN  # pylint: disable=C0415

    explainer = CaseExplainer()
    row = pd.read_csv(DATA_PATH).sample(1).iloc[0]
    symptoms = [s for s in explainer.symptom_columns if row[s] == 1]
    answer = row[TARGET_COLUMN]

    print(f"\nSymptômes du cas : {', '.join(symptoms)}")
    print(f"Bonne réponse     : {answer}\n")
    choices = explainer.predict_top_k(symptoms)
    print("4 choix proposés par le modèle :")
    for choice in choices:
        print(f"  - {choice['disease']} ({choice['probability']:.1%})")

    for choice in choices:
        if choice["disease"] == answer:
            continue
        result = explainer.explain(symptoms, answer, versus=choice["disease"])
        print(f"\nPourquoi '{answer}' plutôt que '{result['versus']}' ?")
        for f in result["factors"] + result["absent_clues"]:
            state = "présent" if f["present"] else "absent"
            print(
                f"  - {f['symptom']} ({state}) : {f['contribution']:+.2f} "
                f"(chez {f['freq_disease']:.0%} des malades de {answer}, "
                f"{f['freq_versus']:.0%} de {result['versus']})"
            )
        break


if __name__ == "__main__":
    demo()

# Comparaison de modèles — MediGuess

Scripts : `ml/src/compare_models.py` (tuning + évaluation finale), `ml/src/plot_model_comparison.py` (figures).

## Protocole
- Dataset : 246 823 cas, 328 symptômes binaires, 721 maladies.
- Split identique à `train_model.ipynb` : 80/20 stratifié, seed 42 → test = 49 365 cas.
- Tuning : 60 000 cas tirés du train (≥ 2 par maladie), validation 20 000 cas tirés du train. Le test n'est utilisé qu'à la fin.
- Boosting : early stopping (15 itérations sans amélioration de la log-loss de validation).
- Métriques : top-1, top-4 (bonne réponse parmi les 4 choix du jeu), log-loss, taille, temps.

## Résultats sur le test

| Modèle | Réglage | Top-1 | Top-4 | Log-loss | Taille | Entraînement |
|---|---|---|---|---|---|---|
| **Naive Bayes (Bernoulli)** | alpha = 0,01 | **87,2 %** | **97,6 %** | **0,29** | 3,6 Mo | 3 s |
| Régression logistique | C = 10 | 86,6 % | 97,5 % | 0,31 | 0,9 Mo | 4 min |
| XGBoost | prof. 4, lr 0,3, 69 itérations | 84,4 % | 96,3 % | 0,46 | 55 Mo | 32 min |
| Random Forest (actuel) | 200 arbres, prof. 30, feuille 2 | 77,3 % | 89,0 % | — | 5,3 Go | 41 s |

Plafond théorique : 8,4 % des cas ont exactement les mêmes symptômes qu'un cas d'une autre maladie → top-1 max ≈ 91,6 %, top-4 max ≈ 99,2 %.

## Ce qu'il faut retenir
1. **Naive Bayes gagne, et ce n'est pas un hasard** : à maladie fixée, les symptômes sont quasi indépendants (corrélation moyenne 0,02 entre symptômes, contre 0,05 tous cas confondus). Le dataset « augmenté » a probablement été généré en tirant chaque symptôme indépendamment, ce qui est exactement l'hypothèse du Naive Bayes.
2. **Random Forest** : la limite de profondeur (30) le pénalise fortement (84 % sans limite sur 60k cas, mais ≥ 3 Go pour seulement 50 arbres → ingérable en déploiement).
3. **XGBoost** plafonne vers 82-84 % quel que soit le réglage (prof. 4 à 8, lr 0,1 ou 0,3, sous-échantillonnage). Il est 600 fois plus lent à entraîner que le Naive Bayes.
4. **LightGBM** diverge dès la 2e itération avec 721 classes (instabilité connue en multiclasse avec beaucoup de classes) → écarté.
5. Configurations non testables faute de RAM (7 Go) : RF profondeur illimitée / 500 arbres, Extra Trees profondeur illimitée.

## Limite à mentionner
Le dataset est synthétique/augmenté : les scores mesurent la capacité à retrouver le générateur, pas une performance clinique réelle.

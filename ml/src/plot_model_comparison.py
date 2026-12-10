"""Graphiques de la comparaison de modèles (pour le diaporama).

Lit ml/results/tuning_results.json, final_results.json, boosting_curves.json
(produits par compare_models.py) et écrit des PNG 16:9 dans ml/results/figures/.

Usage : python -m ml.src.plot_model_comparison
"""

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

RESULTS = Path(__file__).resolve().parents[2] / "ml" / "results"
FIG_DIR = RESULTS / "figures"

# Couleur fixe par famille (ne dépend pas du classement)
FAMILY_COLORS = {
    "Random Forest": "#257de0",
    "XGBoost": "#f47230",
    "LightGBM": "#00b894",
    "Extra Trees": "#6a4ce2",
    "Régression logistique": "#ee7fac",
    "Naive Bayes": "#8a8a8a",
}
TEXT = "#191919"
TEXT_2 = "#666666"
GRID = "#e6e6e6"
CEILING_TOP1 = 0.916  # plafond calculé : même symptômes, maladies différentes
BASELINE_TOP1 = 0.773  # modèle actuel (models/metadata.json)

plt.rcParams.update({
    "font.family": "DejaVu Sans",
    "font.size": 13,
    "axes.edgecolor": GRID,
    "axes.labelcolor": TEXT_2,
    "xtick.color": TEXT_2,
    "ytick.color": TEXT,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "figure.dpi": 100,
})


def title(ax, main, sub):
    ax.set_title(main, loc="left", fontsize=20, fontweight="bold", color=TEXT, pad=34)
    ax.text(0, 1.02, sub, transform=ax.transAxes, fontsize=13, color=TEXT_2, va="bottom")


def legend_families(ax, families, loc="lower right"):
    handles = [plt.Rectangle((0, 0), 1, 1, color=FAMILY_COLORS[f]) for f in families]
    ax.legend(handles, families, loc=loc, frameon=False, fontsize=12)


def fig_grid(tuning):
    """Toutes les configurations testées, top-1 (barre) et top-4 (losange)."""
    order = tuning.groupby("family")["top1"].max().sort_values().index
    df = pd.concat([tuning[tuning.family == f].sort_values("top1") for f in order])
    fig, ax = plt.subplots(figsize=(16, 9))
    y = range(len(df))
    ax.barh(list(y), df.top1 * 100, height=0.72,
            color=[FAMILY_COLORS[f] for f in df.family], edgecolor="white", linewidth=2)
    ax.scatter(df.top4 * 100, list(y), marker="D", s=46, color=TEXT, zorder=3,
               label="Top-4 (bonne réponse parmi les 4 choix)")
    for yi, (t1, name) in enumerate(zip(df.top1, df.name)):
        ax.text(t1 * 100 - 0.8, yi, f"{t1 * 100:.1f} %", va="center", ha="right",
                color="white", fontsize=11, fontweight="bold")
    ax.set_yticks(list(y))
    ax.set_yticklabels(df.name, fontsize=11.5)
    ax.axvline(CEILING_TOP1 * 100, color=TEXT_2, ls="--", lw=1.5)
    ax.text(CEILING_TOP1 * 100 + 0.4, len(df) - 0.5, "plafond\ntop-1\n91,6 %",
            color=TEXT_2, fontsize=11, va="top")
    lo = max(0, (df.top1.min() * 100) - 15)
    ax.set_xlim(lo, 101)
    ax.set_xlabel("Accuracy sur la validation (%)")
    ax.grid(axis="x", color=GRID)
    ax.set_axisbelow(True)
    title(ax, "Recherche d'hyperparamètres : 21 configurations testées",
          "Barre = top-1 (bonne maladie en 1er) · losange = top-4 · "
          "60 000 cas d'entraînement, 20 000 de validation")
    handles = [plt.Rectangle((0, 0), 1, 1, color=FAMILY_COLORS[f]) for f in order[::-1]]
    handles.append(plt.Line2D([], [], marker="D", ls="", color=TEXT, markersize=7))
    ax.legend(handles, list(order[::-1]) + ["Top-4"], loc="upper center",
              bbox_to_anchor=(0.42, -0.07), ncol=7, frameon=False, fontsize=12)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "1_grille_hyperparametres.png", dpi=160)
    plt.close(fig)


def fig_final(final):
    """Meilleur réglage de chaque famille, réentraîné sur tout le train,
    évalué sur le test (49 365 cas jamais vus)."""
    df = final.sort_values("top1")
    fig, ax = plt.subplots(figsize=(16, 9))
    y = list(range(len(df)))
    h = 0.36
    ax.barh([i + h / 2 for i in y], df.top1 * 100, height=h, edgecolor="white", linewidth=2,
            color=[FAMILY_COLORS[f] for f in df.family])
    ax.barh([i - h / 2 for i in y], df.top4 * 100, height=h, edgecolor="white", linewidth=2,
            color=[FAMILY_COLORS[f] for f in df.family], alpha=0.45)
    for i, (t1, t4) in enumerate(zip(df.top1, df.top4)):
        ax.text(t1 * 100 - 0.4, i + h / 2, f"top-1  {t1 * 100:.1f} %", va="center",
                ha="right", fontsize=13, color="white", fontweight="bold")
        ax.text(t4 * 100 - 0.4, i - h / 2, f"top-4  {t4 * 100:.1f} %", va="center",
                ha="right", fontsize=12, color=TEXT, fontweight="bold")
    ax.set_yticks(y)
    ax.set_yticklabels([f"{f}\n{n}" for f, n in zip(df.family, df.name)], fontsize=12)
    ax.axvline(BASELINE_TOP1 * 100, color=TEXT_2, ls=":", lw=1.5, zorder=0)
    ax.text(BASELINE_TOP1 * 100, -0.75, " modèle actuel\n top-1 77,3 %", color=TEXT_2,
            fontsize=11, va="center")
    ax.axvline(CEILING_TOP1 * 100, color=TEXT_2, ls="--", lw=1.5, zorder=0)
    ax.text(CEILING_TOP1 * 100, -0.75, " plafond top-1\n 91,6 %", color=TEXT_2, fontsize=11,
            va="center")
    lo = max(0, df.top1.min() * 100 - 12)
    ax.set_xlim(lo, 100)
    ax.set_ylim(-1.2, len(df) - 0.4)
    ax.set_xlabel("Accuracy sur le jeu de test (%)")
    ax.grid(axis="x", color=GRID)
    ax.set_axisbelow(True)
    title(ax, "Résultat final sur 49 365 cas de test jamais vus",
          "Meilleur réglage de chaque famille, réentraîné sur les 197 458 cas d'entraînement")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "2_resultat_final_test.png", dpi=160)
    plt.close(fig)


def fig_tradeoff(final):
    """Précision vs taille du modèle : ce qui compte pour le déploiement."""
    fig, ax = plt.subplots(figsize=(16, 9))
    for _, r in final.iterrows():
        ax.scatter(r.size_mb, r.top1 * 100, s=260, color=FAMILY_COLORS[r.family],
                   edgecolor="white", linewidth=2, zorder=3)
        fit = f"{r.fit_s:.0f} s" if r.fit_s < 90 else f"{r.fit_s / 60:.0f} min"
        ax.annotate(f"{r.family}\n{r.size_mb:,.1f} Mo · entraînement {fit}"
                    .replace(",", " ").replace(".", ","),
                    (r.size_mb, r.top1 * 100), xytext=(14, 0), textcoords="offset points",
                    va="center", fontsize=12, color=TEXT)
    ax.set_xscale("log")
    ax.set_xlabel("Taille du modèle sur disque (Mo, échelle logarithmique)")
    ax.set_ylabel("Top-1 sur le test (%)")
    ax.grid(color=GRID)
    ax.set_axisbelow(True)
    xmin, xmax = final.size_mb.min(), final.size_mb.max()
    ax.set_xlim(xmin / 3, xmax * 20)
    title(ax, "Précision contre poids du modèle",
          "En haut à gauche = idéal : précis et assez léger pour un déploiement serverless")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "3_compromis_taille_precision.png", dpi=160)
    plt.close(fig)


def fig_curves(curves, tuning):
    """Courbes d'apprentissage des modèles de boosting (log-loss de validation)."""
    # Deux panneaux à échelles distinctes : XGBoost converge (zoom sur la
    # fin), LightGBM diverge dès la 2e itération avec 721 classes.
    fig, axes = plt.subplots(1, 2, figsize=(16, 9), gridspec_kw={"width_ratios": [2.2, 1]})
    panels = [
        ("XGBoost", "converge, arrêt automatique (early stopping)", (0.5, 1.5)),
        ("LightGBM", "diverge dès la 2e itération", None),
    ]
    styles = ["-", "--", ":", "-.", (0, (5, 1))]
    for ax, (family, sub, ylim) in zip(axes, panels):
        names = [n for n in tuning[tuning.family == family].name if n in curves]
        for name, ls in zip(names, styles):
            c = curves[name]
            label = name.replace("XGB ", "").replace("LGBM ", "")
            ax.plot(range(1, len(c) + 1), c, ls=ls, lw=2.4, color=FAMILY_COLORS[family],
                    label=label)
        ax.set_title(f"{family} — {sub}", loc="left", fontsize=14, color=TEXT,
                     fontweight="bold")
        ax.set_xlabel("Itérations de boosting")
        ax.grid(color=GRID)
        ax.set_axisbelow(True)
        if ylim:
            ax.set_ylim(*ylim)
        ax.legend(frameon=False, fontsize=11.5, handlelength=3,
                  loc="upper right" if ylim else "lower right")
    axes[0].set_ylabel("Log-loss de validation (plus bas = mieux)")
    fig.suptitle("Courbes d'apprentissage des modèles de boosting", x=0.02, ha="left",
                 fontsize=20, fontweight="bold", color=TEXT)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "4_courbes_apprentissage_boosting.png", dpi=160)
    plt.close(fig)


def main():
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    tuning = pd.DataFrame(json.loads((RESULTS / "tuning_results.json").read_text()))
    fig_grid(tuning)
    curves_path = RESULTS / "boosting_curves.json"
    if curves_path.exists():
        fig_curves(json.loads(curves_path.read_text()), tuning)
    final_path = RESULTS / "final_results.json"
    if final_path.exists():
        final = pd.DataFrame(json.loads(final_path.read_text()))
        fig_final(final)
        fig_tradeoff(final)
    print(f"Figures écrites dans {FIG_DIR}")


if __name__ == "__main__":
    main()

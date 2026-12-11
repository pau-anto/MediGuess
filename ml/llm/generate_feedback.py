"""Feedback (en anglais) rédigé par un LLM local, ancré sur les fiches MedlinePlus (RAG).

Pour chaque cas de la banque et chaque réponse possible du joueur :
1. Retrieval : on découpe les fiches MedlinePlus (data/disease_sheets.json)
   en passages, et on récupère dans la fiche de la bonne réponse et dans
   celle du choix du joueur les passages les plus pertinents pour le cas
   (TF-IDF sur les noms des maladies + symptômes du cas). Le 1er passage
   (la définition) est toujours gardé.
2. Prompt : faits du modèle (symptômes décisifs + pourcentages, calculés
   exactement par explain.py) + passages récupérés + consignes strictes
   (s'appuyer uniquement sur ces éléments, ne pas inventer).
3. Génération : LLM open source qui tourne en local via Ollama
   (https://ollama.com), sans API externe ni GPU payant.

Le texte est pré-calculé et stocké dans backend/data/case_bank.json
(champ "llm_feedback") : le jeu en ligne n'appelle jamais le LLM. Les cas
sans texte généré gardent le feedback calculé (game.build_feedback).

Le script est reprenable : il sauvegarde régulièrement et saute les cas
déjà traités. On peut donc le lancer une nuit, l'arrêter, le relancer.

Prérequis :
    ollama pull qwen2.5:7b      # ou mistral, llama3.1:8b...
    ollama serve                # si pas déjà lancé

Usage (depuis la racine du repo) :
    python -m ml.llm.generate_feedback --limit 5 --dry-run   # voir les prompts
    python -m ml.llm.generate_feedback --limit 5             # tester 5 cas
    python -m ml.llm.generate_feedback                       # toute la banque
"""

import argparse
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

from ml.src.build_disease_sheets import SHEETS_PATH

REPO_ROOT = Path(__file__).resolve().parents[2]
BANK_PATH = REPO_ROOT / "backend" / "data" / "case_bank.json"
OLLAMA_URL = "http://localhost:11434/api/generate"
DEFAULT_MODEL = "qwen2.5:7b"  # meilleur que le 3b au test (déc. 2026)
CHUNK_CHARS = 500  # taille cible d'un passage
PASSAGES_PER_SHEET = 2
SAVE_EVERY = 20  # cas


# ----------------------------------------------------------------------
# Retrieval
# ----------------------------------------------------------------------
def split_passages(text, size=CHUNK_CHARS):
    """Découpe un résumé en passages d'environ `size` caractères, sans
    couper une ligne (une ligne = un paragraphe ou un point de liste)."""
    passages, current = [], ""
    for line in text.split("\n"):
        # Un intertitre (« How is X diagnosed? ») ouvre un nouveau passage :
        # sinon il pourrait finir un passage sans sa réponse.
        if current and (len(current) + len(line) > size or line.endswith("?")):
            passages.append(current.strip())
            current = ""
        current += line + "\n"
    if current.strip():
        passages.append(current.strip())
    return passages


class SheetRetriever:
    def __init__(self, sheets):
        self.sheets = sheets
        self.passages, self.owner = [], []
        for disease, sheet in sheets.items():
            for passage in split_passages(sheet["summary"]):
                self.passages.append(passage)
                self.owner.append(disease)
        self.owner = np.array(self.owner)
        self.vectorizer = TfidfVectorizer(stop_words="english", sublinear_tf=True)
        self.matrix = self.vectorizer.fit_transform(self.passages)

    def retrieve(self, disease, query, k=PASSAGES_PER_SHEET):
        """Passages de la fiche de `disease` les plus proches de `query`.
        Le 1er passage de la fiche (définition) est toujours inclus."""
        idx = np.flatnonzero(self.owner == disease)
        if len(idx) == 0:
            return []
        scores = (self.matrix[idx] @ self.vectorizer.transform([query]).T).toarray().ravel()
        best = [idx[0]] + [i for i in idx[np.argsort(scores)[::-1]] if i != idx[0]]
        return [self.passages[i] for i in sorted(best[:k])]


# ----------------------------------------------------------------------
# Prompt
# ----------------------------------------------------------------------
# Leçons du 1er essai (qwen2.5:3b) : un petit modèle confond les rôles (dit
# « correct » à une mauvaise réponse), mélange les fiches des 2 maladies,
# inverse les symptômes absents et s'adresse au joueur comme au patient.
# D'où : 1re phrase écrite par le code, faits réduits et formulés en clair,
# fiche de l'autre maladie limitée à sa définition, contrôle a posteriori.
INSTRUCTIONS = """You write short feedback for MediGuess, a health-awareness quiz \
game. The player acts as a doctor who examined a fictional patient. The correct \
diagnosis was {answer}. The player chose {chosen}.

Write exactly 2 sentences in plain, everyday English:
- Sentence 1: explain why this patient fits {answer} better than {versus}, using \
the clues below. Present the percentages as "in our data".
- Sentence 2: one useful fact about {answer}, taken from the MedlinePlus text about \
{answer} (what it is, or when to see a doctor).

Rules:
- Do NOT say whether the player was right or wrong: this was already said.
- Talk about "the patient". Never write "your symptoms" or "your eye".
- Use only the clues and texts below. Do not add any other number or medical fact.
- Facts from the text about {versus} are NOT about {answer}.
- Do not start a sentence with "One useful fact" and do not mention \
"MedlinePlus" or "the text".
- Output only the 2 sentences, nothing else."""


def pct(value):
    return f"{round(value * 100)}%"


def format_clues(explanation):
    """Faits du modèle, réduits à ce qu'un petit LLM ne peut pas mal lire :
    les symptômes PRÉSENTS qui orientent vers la bonne réponse, et au plus
    une absence parlante (symptôme typique de l'autre maladie, absent ici).
    Renvoie (texte, pourcentages autorisés dans la réponse)."""
    answer, versus = explanation["disease"], explanation["versus"]
    lines, allowed = [], set()
    present = [f for f in explanation["factors"] if f["present"] and f["direction"] == "pour"]
    absent = [f for f in explanation.get("absent_clues", []) if f["direction"] == "pour"]
    for f in present[:2]:
        lines.append(
            f"- The patient HAS {f['symptom']}. In our data it appears in "
            f"{pct(f['freq_disease'])} of {answer} cases versus "
            f"{pct(f['freq_versus'])} of {versus} cases."
        )
        allowed |= {pct(f["freq_disease"]), pct(f["freq_versus"])}
    for f in absent[:1]:
        lines.append(
            f"- The patient does NOT have {f['symptom']}, although in our data it "
            f"appears in {pct(f['freq_versus'])} of {versus} cases "
            f"(versus {pct(f['freq_disease'])} of {answer} cases)."
        )
        allowed |= {pct(f["freq_disease"]), pct(f["freq_versus"])}
    if not lines:
        lines.append(f"- No single symptom clearly separates {answer} from {versus} here.")
    return "\n".join(lines), allowed


def build_prompt(case, chosen, explanation, retriever):
    """Renvoie (1re phrase écrite par le code, prompt, % autorisés)."""
    answer, versus = case["answer"], explanation["versus"]
    if chosen == answer:
        opening = f"Correct, it was {answer}!"
    else:
        opening = f"Not quite: it was {answer}, not {chosen}."
    clues, allowed = format_clues(explanation)
    query = " ".join([answer, versus] + case["symptoms"])
    # Les intertitres des fiches (« What is X? ») sont retirés : le petit
    # modèle les recopiait tels quels.
    answer_text = "\n".join(
        line for line in "\n".join(retriever.retrieve(answer, query)).split("\n")
        if not line.endswith("?")
    )
    versus_text = retriever.retrieve(versus, query, k=1)[0] if retriever.retrieve(versus, query, k=1) else ""
    prompt = "\n\n".join(
        [
            INSTRUCTIONS.format(answer=answer, versus=versus, chosen=chosen),
            f"## Patient's symptoms\n{', '.join(case['symptoms'])}",
            f"## Clues ({answer} versus {versus})\n{clues}",
            f"## MedlinePlus text about {answer} (use it for sentence 2)\n{answer_text}",
            f"## MedlinePlus definition of {versus} (context only, NOT about {answer})\n"
            f"{versus_text}",
        ]
    )
    return opening, prompt, allowed


# ----------------------------------------------------------------------
# Contrôle du texte généré
# ----------------------------------------------------------------------
TALKS_TO_PATIENT = re.compile(
    r"\b(your (symptoms?|eyes?|condition)|you (described|are experiencing)"
    r"|symptoms you)\b", re.I)
JUDGES_ANSWER = re.compile(
    r"\b(which (is|was) (not )?correct|correctly|right answer|wrong answer|you (found|got|picked|chose))\b",
    re.I)


MENTIONS_SOURCE = re.compile(r"\b(medlineplus|the (medlineplus )?text|one useful fact)\b", re.I)


def validate(text, allowed):
    """Raison du refus, ou None si le texte est acceptable."""
    numbers = set(re.findall(r"\d+(?:\.\d+)?\s?%", text))
    unknown = {n.replace(" ", "") for n in numbers} - allowed
    if unknown:
        return f"pourcentage inventé {sorted(unknown)}"
    if TALKS_TO_PATIENT.search(text):
        return "s'adresse au joueur comme au patient"
    if JUDGES_ANSWER.search(text):
        return "juge la réponse du joueur"
    if MENTIONS_SOURCE.search(text):
        return "cite la source ou une formule interdite"
    if len(re.findall(r"[.!?](\s|$)", text)) > 4:
        return "trop long"
    return None


# ----------------------------------------------------------------------
# Génération
# ----------------------------------------------------------------------
def ollama_generate(prompt, model, seed=0, url=OLLAMA_URL, timeout=300):
    body = json.dumps(
        {
            "model": model,
            "prompt": prompt,
            "stream": False,
            # Température basse : on veut reformuler les faits, pas créer.
            # seed : une autre graine à chaque nouvel essai après un refus.
            "options": {"temperature": 0.2, "num_predict": 160, "seed": seed},
        }
    ).encode()
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())["response"].strip()


def check_ollama(model, url=OLLAMA_URL):
    """Vérifie avant de commencer qu'Ollama répond et que le modèle est
    installé ; sinon, message clair au lieu d'une erreur HTTP brute."""
    tags_url = url.replace("/api/generate", "/api/tags")
    try:
        with urllib.request.urlopen(tags_url, timeout=10) as response:
            installed = [m["name"] for m in json.loads(response.read())["models"]]
    except urllib.error.URLError as err:
        raise SystemExit(
            "Ollama ne répond pas sur localhost:11434. Lancez l'application Ollama "
            f"(ou « ollama serve ») puis réessayez. ({err})"
        ) from err
    # « qwen2.5:7b » est installé sous ce nom ; « mistral » sous « mistral:latest »
    if model not in installed and f"{model}:latest" not in installed:
        raise SystemExit(
            f"Modèle « {model} » non installé dans Ollama.\n"
            f"  Modèles installés : {', '.join(installed) or 'aucun'}\n"
            f"  -> ollama pull {model}\n"
            f"  ou relancez avec --model <un des modèles installés>"
        )


def clean(text):
    """Retire les éventuels guillemets / titres ajoutés par le modèle."""
    text = re.sub(r"^\s*(#+.*|\*\*.*\*\*)\n", "", text).strip()
    # Le modèle met parfois ses phrases en liste (« - ») : on retire les puces
    text = re.sub(r"(?m)^\s*[-*•]\s+", "", text)
    # Une seule ligne : le modèle sépare souvent ses 2 phrases par un saut
    text = re.sub(r"\s+", " ", text)
    return text.strip('"').strip()


MAX_ATTEMPTS = 3


def feedbacks_to_generate(case):
    """(clé, réponse du joueur, explication) pour chaque réponse possible.
    Clé "correct" = bonne réponse ; sinon le nom du distracteur choisi."""
    yield "correct", case["answer"], case["explanation"]
    for choice, explanation in case["explanations"].items():
        yield choice, choice, explanation


def generate_checked(prompt, allowed, generate):
    """Jusqu'à MAX_ATTEMPTS essais ; None si tous sont refusés (le jeu
    affichera alors le feedback calculé)."""
    for attempt in range(MAX_ATTEMPTS):
        text = clean(generate(prompt, attempt))
        reason = validate(text, allowed)
        if reason is None:
            return text, attempt
        print(f"    refusé (essai {attempt + 1}) : {reason}\n      {text}")
    return None, MAX_ATTEMPTS


def run(bank, retriever, generate, limit=None, dry_run=False, save=None):
    """generate(prompt, seed) -> texte. Les clés déjà présentes (même à None,
    après échec) sont sautées : le script est reprenable."""
    done = 0
    for n, case in enumerate(bank["cases"], start=1):
        if limit is not None and done >= limit:
            break
        existing = case.setdefault("llm_feedback", {})
        todo = [t for t in feedbacks_to_generate(case) if t[0] not in existing]
        if not todo:
            continue
        for key, chosen, explanation in todo:
            opening, prompt, allowed = build_prompt(case, chosen, explanation, retriever)
            if dry_run:
                print(f"\n{'=' * 70}\nCase {n}, answer \"{chosen}\"\n{'=' * 70}\n{prompt}")
                continue
            start = time.time()
            text, _ = generate_checked(prompt, allowed, generate)
            existing[key] = f"{opening} {text}" if text else None
            shown = existing[key] or "(échec : feedback calculé conservé)"
            print(f"[cas {n}] {key} ({time.time() - start:.0f}s)\n  {shown}\n")
        done += 1
        if save and not dry_run and done % SAVE_EVERY == 0:
            save(bank)
    if save and not dry_run:
        save(bank)
    return done


def main():
    parser = argparse.ArgumentParser(description="Feedback LLM + RAG MedlinePlus.")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Modèle Ollama.")
    parser.add_argument("--limit", type=int, default=None, help="Nb de cas à traiter.")
    parser.add_argument("--dry-run", action="store_true", help="Affiche les prompts.")
    parser.add_argument("--bank", default=str(BANK_PATH))
    parser.add_argument(
        "--overwrite", action="store_true",
        help="Efface les textes déjà générés et recommence (ex. après un changement de prompt).",
    )
    args = parser.parse_args()

    with open(args.bank, encoding="utf-8") as f:
        bank = json.load(f)
    with open(SHEETS_PATH, encoding="utf-8") as f:
        retriever = SheetRetriever(json.load(f)["sheets"])
    if args.overwrite:
        for case in bank["cases"]:
            case.pop("llm_feedback", None)

    def save(data):
        with open(args.bank, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

    if not args.dry_run:
        check_ollama(args.model)
    done = run(
        bank, retriever, lambda p, seed: ollama_generate(p, args.model, seed),
        limit=args.limit, dry_run=args.dry_run, save=save,
    )
    total = sum(1 for c in bank["cases"] if len(c.get("llm_feedback", {})) == 4)
    failed = sum(v is None for c in bank["cases"] for v in c.get("llm_feedback", {}).values())
    if not args.dry_run:
        print(f"{done} cas traités ; {total}/{len(bank['cases'])} cas complets ; "
              f"{failed} textes refusés (feedback calculé conservé).")


if __name__ == "__main__":
    main()

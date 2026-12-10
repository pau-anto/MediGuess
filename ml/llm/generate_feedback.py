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
import urllib.request
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

from ml.src.build_disease_sheets import SHEETS_PATH

REPO_ROOT = Path(__file__).resolve().parents[2]
BANK_PATH = REPO_ROOT / "backend" / "data" / "case_bank.json"
OLLAMA_URL = "http://localhost:11434/api/generate"
DEFAULT_MODEL = "qwen2.5:7b"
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
INSTRUCTIONS = """You are the teaching assistant of MediGuess, a health-awareness \
game for the general public. The player sees the symptoms of a fictional patient and \
picks a disease out of 4.

Write the feedback for the player, in English, addressing them as "you", in 3 to 4 \
short sentences:
1. {opening}
2. Explain what sets {answer} apart from {versus}, based on the deciding symptoms \
below.
3. Add one useful fact about {answer} taken from the MedlinePlus excerpts (what it \
is, or when to see a doctor).

Strict rules:
- Use ONLY the information provided below. Do not invent any number, symptom, \
treatment or medical fact.
- The percentages come from a training dataset, not from clinical studies: present \
them as "in our data". If a deciding symptom seems unrelated to the MedlinePlus \
excerpts, only say that it guided the model, without presenting it as a typical \
medical sign.
- Use plain, everyday language.
- No personal diagnosis or treatment advice; you may remind the player to see a \
health professional.
- Reply with the feedback text only, no title and no list."""


def format_factors(explanation):
    lines = []
    for f in explanation["factors"] + explanation.get("absent_clues", []):
        state = "present in the patient" if f["present"] else "ABSENT in the patient"
        towards = explanation["disease"] if f["direction"] == "pour" else explanation["versus"]
        lines.append(
            f"- {f['symptom']} ({state}, points towards {towards}): present in "
            f"{f['freq_disease']:.0%} of {explanation['disease']} cases in our data, "
            f"versus {f['freq_versus']:.0%} of {explanation['versus']} cases"
        )
    return "\n".join(lines)


def build_prompt(case, chosen, explanation, retriever):
    answer, versus = case["answer"], explanation["versus"]
    correct = chosen == answer
    opening = (
        "Briefly congratulate the player: they found the right answer."
        if correct
        else f"Kindly tell the player it was not {versus} but {answer}."
    )
    query = " ".join([answer, versus] + case["symptoms"])
    sources = []
    for disease in (answer, versus):
        sheet = retriever.sheets[disease]
        excerpt = "\n".join(retriever.retrieve(disease, query))
        # Fiche d'un autre nom (synonyme ou famille de maladies) : on le dit
        same = re.sub(r"\W", "", sheet["topic"].lower()) in re.sub(r"\W", "", disease)
        scope = "" if same else f' (page "{sheet["topic"]}", which covers {disease})'
        sources.append(f"### MedlinePlus excerpt on {disease}{scope}\n{excerpt}")
    return "\n\n".join(
        [
            INSTRUCTIONS.format(opening=opening, answer=answer, versus=versus),
            f"## The case\nPatient's symptoms: {', '.join(case['symptoms'])}\n"
            f"Correct answer: {answer}\nPlayer's answer: {chosen}",
            f"## Deciding symptoms (exact model computation, {answer} versus {versus})\n"
            + format_factors(explanation),
            "## MedlinePlus excerpts\n" + "\n\n".join(sources),
        ]
    )


# ----------------------------------------------------------------------
# Génération
# ----------------------------------------------------------------------
def ollama_generate(prompt, model, url=OLLAMA_URL, timeout=300):
    body = json.dumps(
        {
            "model": model,
            "prompt": prompt,
            "stream": False,
            # Température basse : on veut reformuler les faits, pas créer
            "options": {"temperature": 0.2, "num_predict": 300},
        }
    ).encode()
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())["response"].strip()


def clean(text):
    """Retire les éventuels guillemets / titres ajoutés par le modèle."""
    text = re.sub(r"^\s*(#+.*|\*\*.*\*\*)\n", "", text).strip()
    return text.strip('"').strip()


def feedbacks_to_generate(case):
    """(clé, réponse du joueur, explication) pour chaque réponse possible.
    Clé "correct" = bonne réponse ; sinon le nom du distracteur choisi."""
    yield "correct", case["answer"], case["explanation"]
    for choice, explanation in case["explanations"].items():
        yield choice, choice, explanation


def run(bank, retriever, generate, limit=None, dry_run=False, save=None):
    done = 0
    for n, case in enumerate(bank["cases"], start=1):
        if limit is not None and done >= limit:
            break
        existing = case.setdefault("llm_feedback", {})
        todo = [t for t in feedbacks_to_generate(case) if t[0] not in existing]
        if not todo:
            continue
        for key, chosen, explanation in todo:
            prompt = build_prompt(case, chosen, explanation, retriever)
            if dry_run:
                print(f"\n{'=' * 70}\nCase {n}, answer \"{chosen}\"\n{'=' * 70}\n{prompt}")
                continue
            start = time.time()
            existing[key] = clean(generate(prompt))
            print(f"[cas {n}] {key} ({time.time() - start:.0f}s)\n  {existing[key]}\n")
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
    args = parser.parse_args()

    with open(args.bank, encoding="utf-8") as f:
        bank = json.load(f)
    with open(SHEETS_PATH, encoding="utf-8") as f:
        retriever = SheetRetriever(json.load(f)["sheets"])

    def save(data):
        with open(args.bank, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

    done = run(
        bank, retriever, lambda p: ollama_generate(p, args.model),
        limit=args.limit, dry_run=args.dry_run, save=save,
    )
    total = sum(1 for c in bank["cases"] if len(c.get("llm_feedback", {})) == 4)
    if not args.dry_run:
        print(f"{done} cas traités ; {total}/{len(bank['cases'])} cas complets.")


if __name__ == "__main__":
    main()

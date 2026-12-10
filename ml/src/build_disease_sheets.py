"""Associe chaque maladie du dataset à sa fiche MedlinePlus (base du RAG).

MedlinePlus (NIH, bibliothèque nationale de médecine des États-Unis) publie
ses ~1 000 fiches santé grand public en XML, librement réutilisables à
condition de citer la source (« Source : MedlinePlus.gov »).

Téléchargement : https://medlineplus.gov/xml.html
  -> « MedlinePlus Compressed Health Topic XML » (zip ~5 Mo), à dézipper.

Correspondance maladie -> fiche, en 3 passes :
1. précise : nom, synonyme (« also called »), renvoi ou descripteur MeSH
   d'une fiche, ou titre d'un de ses articles détaillés ;
2. générale : même chose après avoir retiré les qualificatifs
   (« acute », « of the hip »...) -> fiche de la famille de maladies
   (ex. « fracture of the rib » -> « Fractures ») ;
3. corrections manuelles (REMAP / DROP ci-dessous), issues d'une relecture
   des correspondances générales.

Les maladies sans fiche sont exclues du jeu : train.py et
build_case_bank.py ne gardent que les maladies présentes dans la sortie.

Sorties :
- data/disease_sheets.json : maladie -> fiche (titre, lien, niveau,
  synonymes, résumé en texte brut) ;
- data/disease_medlineplus.csv : la même table en CSV, pour la relecture.

Usage (depuis la racine du repo) :
    python -m ml.src.build_disease_sheets --xml chemin/mplus_topics_AAAA-MM-JJ.xml
"""

import argparse
import csv
import html
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_PATH = REPO_ROOT / "data" / "cleaned_dataset.csv"
SHEETS_PATH = REPO_ROOT / "data" / "disease_sheets.json"
CSV_PATH = REPO_ROOT / "data" / "disease_medlineplus.csv"
TARGET_COLUMN = "diseases"

# Qualificatifs retirés pour la correspondance « générale »
QUALIFIERS = (
    r"\b(acute|chronic|benign|primary|secondary|recurrent|simple|complex|"
    r"severe|mild|idiopathic|congenital|infectious|viral|bacterial|"
    r"of the \w+|of \w+|due to .*|in pregnancy)\b"
)

# Relecture manuelle des correspondances générales (déc. 2026) :
# la fiche trouvée automatiquement était fausse, une meilleure existe.
REMAP = {
    "ischemic heart disease": "Coronary Artery Disease",
    "knee ligament or meniscus tear": "Knee Injuries and Disorders",
    "neuropathy due to drugs": "Peripheral Nerve Disorders",
    "problem during pregnancy": "Health Problems in Pregnancy",
    "threatened pregnancy": "Miscarriage",
    "missed abortion": "Miscarriage",
    "substance-related mental disorder": "Drug Use and Addiction",
    "friedrich ataxia": "Friedreich Ataxia",
    "pituitary adenoma": "Pituitary Tumors",
    "adrenal adenoma": "Adrenal Gland Disorders",
    "nonalcoholic liver disease (nash)": "Steatotic Liver Disease",
    "hypertension of pregnancy": "High Blood Pressure in Pregnancy",
    "intracranial hemorrhage": "Hemorrhagic Stroke",
    "epidural hemorrhage": "Head Injuries",
    "subdural hemorrhage": "Head Injuries",
    "poisoning due to opioids": "Opioid Overdose",
}
# ... ou aucune fiche pertinente : maladie exclue.
DROP = {
    "acute fatty liver of pregnancy (aflp)",
    "cerebral edema",
    "cranial nerve palsy",
    "dermatitis due to sun exposure",
    "idiopathic nonmenstrual bleeding",
    "heart contusion",
    "lung contusion",
    "pain after an operation",
    "vitreous hemorrhage",
    "white blood cell disease",
}


def normalize(text):
    text = text.lower().replace("’", "'")
    text = re.sub(r"[^a-z0-9' ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def variants(name):
    """Formes équivalentes d'un nom : parenthèses, pluriel, sans
    « disease/disorder/syndrome », sans apostrophe."""
    forms = {normalize(name)}
    match = re.match(r"(.*)\((.*)\)", name)
    if match:
        forms |= {normalize(match.group(1)), normalize(match.group(2))}
    extra = set()
    for form in forms:
        extra.add(re.sub(r"'s\b", "", form).replace("'", ""))
        extra.add(form[:-1] if form.endswith("s") else form + "s")
        extra.add(re.sub(r"\b(disease|disorder|syndrome)\b", "", form).strip())
    return {f for f in forms | extra if f}


def html_to_text(raw):
    """Résumé HTML MedlinePlus -> texte brut (listes en lignes « - »).
    La dernière ligne (« NIH: <institut> ») est une signature : retirée."""
    text = re.sub(r"<li[^>]*>", "\n- ", raw)
    text = re.sub(r"</p>|<br\s*/?>|</ul>", "\n", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.split("\n")]
    lines = [line for line in lines if line]
    if lines and re.match(r"^[A-Z]+:", lines[-1]):
        lines = lines[:-1]
    return "\n".join(lines)


def load_topics(xml_path):
    """Fiches anglaises : {titre: fiche} + index nom -> titre."""
    root = ET.parse(xml_path).getroot()
    topics, by_name, by_article = {}, {}, {}
    for node in root.findall("health-topic"):
        if node.get("language") != "English":
            continue
        title = node.get("title")
        topics[title] = {
            "topic": title,
            "url": node.get("url"),
            "also_called": [e.text for e in node.findall("also-called") if e.text],
            "summary": html_to_text(node.findtext("full-summary", "")),
        }
        names = (
            [title]
            + topics[title]["also_called"]
            + [e.text for e in node.findall("see-reference") if e.text]
            + [e.text for e in node.findall("mesh-heading/descriptor") if e.text]
        )
        for name in names:
            for form in variants(name):
                by_name.setdefault(form, title)
        # Articles détaillés (encyclopédie) rattachés à la fiche
        for site in node.findall("site"):
            if "/ency/" in (site.get("url") or ""):
                for form in variants(site.get("title")):
                    by_article.setdefault(form, (title, site.get("title")))
    return topics, by_name, by_article


def lookup(forms, by_name, by_article):
    for form in forms:
        if form in by_name:
            return by_name[form], None
    for form in forms:
        if form in by_article:
            return by_article[form]
    return None, None


def match_disease(disease, by_name, by_article):
    """Renvoie (titre de fiche, article détaillé ou None, niveau)."""
    if disease in DROP:
        return None, None, None
    if disease in REMAP:
        return REMAP[disease], None, "manuelle"
    title, article = lookup(variants(disease), by_name, by_article)
    if title:
        return title, article, "précise"
    base = re.sub(QUALIFIERS, " ", normalize(re.sub(r"\(.*\)", "", disease)))
    words = base.split()
    for start in range(len(words)):
        candidate = " ".join(words[start:])
        forms = {f for f in variants(candidate) if len(f) > 3}
        title, article = lookup(forms, by_name, by_article)
        if title:
            return title, article, "générale"
    return None, None, None


def build_sheets(diseases, topics, by_name, by_article):
    sheets, missing = {}, []
    for disease in diseases:
        title, article, level = match_disease(disease, by_name, by_article)
        if title is None:
            missing.append(disease)
            continue
        if title not in topics:
            raise ValueError(f"Fiche inconnue dans REMAP : {title}")
        sheets[disease] = {**topics[title], "article": article, "level": level}
    return sheets, missing


def save(sheets, missing, xml_path):
    SHEETS_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source": "MedlinePlus.gov (National Library of Medicine)",
        "source_file": Path(xml_path).name,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "excluded_diseases": sorted(missing),
        "sheets": sheets,
    }
    with open(SHEETS_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    with open(CSV_PATH, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["disease", "medlineplus_topic", "article", "level", "url"])
        for disease, sheet in sorted(sheets.items()):
            writer.writerow(
                [disease, sheet["topic"], sheet["article"] or "", sheet["level"],
                 sheet["url"]]
            )


def load_covered_diseases(path=SHEETS_PATH):
    """Maladies qui ont une fiche (utilisé par train.py), ou None si le
    fichier n'a pas encore été généré."""
    if not Path(path).is_file():
        return None
    with open(path, encoding="utf-8") as f:
        return set(json.load(f)["sheets"])


def main():
    parser = argparse.ArgumentParser(description="Construit les fiches maladies.")
    parser.add_argument("--xml", required=True, help="Fichier mplus_topics_*.xml")
    args = parser.parse_args()

    diseases = sorted(pd.read_csv(DATA_PATH, usecols=[TARGET_COLUMN])[TARGET_COLUMN].unique())
    topics, by_name, by_article = load_topics(args.xml)
    sheets, missing = build_sheets(diseases, topics, by_name, by_article)
    save(sheets, missing, args.xml)

    levels = pd.Series([s["level"] for s in sheets.values()]).value_counts()
    print(f"{len(topics)} fiches MedlinePlus, {len(diseases)} maladies dans le dataset")
    print(f"{len(sheets)} maladies avec fiche :")
    print(levels.to_string())
    print(f"{len(missing)} maladies exclues (sans fiche)")
    print(f"-> {SHEETS_PATH}\n-> {CSV_PATH}")


if __name__ == "__main__":
    main()

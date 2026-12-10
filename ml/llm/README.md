# ml/llm — feedback rédigé par un LLM (RAG MedlinePlus)

| Fichier | Rôle |
|---|---|
| `generate_feedback.py` | Retrieval dans les fiches MedlinePlus + prompt + appel au LLM, écrit les textes dans `backend/data/case_bank.json` (champ `llm_feedback`) |

**Le modèle lui-même n'est pas dans le repo** : Ollama le télécharge dans son propre dossier
(`%USERPROFILE%\.ollama` sous Windows, `~/.ollama` sous macOS/Linux), plusieurs Go.
On choisit le modèle par son nom (`--model qwen2.5:7b`).

## Lancer (Windows, PowerShell, depuis la racine du repo)
```powershell
ollama pull qwen2.5:7b
$env:PYTHONUTF8 = "1"
python -m ml.llm.generate_feedback --limit 1 --dry-run   # voir les prompts, sans LLM
python -m ml.llm.generate_feedback --limit 5             # générer 5 cas
python -m ml.llm.generate_feedback                       # toute la banque (reprenable)
```

Le jeu en ligne n'appelle jamais le LLM : les textes sont pré-calculés. Un cas sans texte
généré affiche le feedback calculé par `backend/src/game.py` (`build_feedback`).

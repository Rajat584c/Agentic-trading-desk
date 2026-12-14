#!/usr/bin/env bash
# One-time setup on macOS.  Run from the project folder:  bash scripts/setup_mac.sh
set -e
cd "$(dirname "$0")/.."

if ! command -v brew >/dev/null; then
  echo "Homebrew not found. Install it first: https://brew.sh"; exit 1
fi
brew list python@3.12 >/dev/null 2>&1 || brew install python@3.12
command -v ollama >/dev/null || brew install ollama
command -v ngrok  >/dev/null || brew install ngrok

PY=$(brew --prefix python@3.12)/bin/python3.12
[ -d .venv ] || "$PY" -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

[ -f .env ] || { cp .env.example .env; echo ">> Created .env: open it and paste your keys."; }

# start Ollama in the background and pull the analyst model (about 5 GB)
(pgrep -x ollama >/dev/null) || (ollama serve >/dev/null 2>&1 &)
sleep 3
ollama pull llama3.1:8b || echo "Ollama pull failed: analysts will fall back to Groq."

python -m pytest -q tests/test_core.py
echo
echo "Next: fill .env, then run  python scripts/check_setup.py"

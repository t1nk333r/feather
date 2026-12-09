#!/usr/bin/env bash
# Local dev launcher: exports .env (the app has no dotenv support) and starts
# waitress via app.py's __main__ block. Not used by Docker or CI.
set -euo pipefail
cd "$(dirname "$0")"
set -a; source .env; set +a
exec ./.venv/bin/python app.py

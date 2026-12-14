#!/usr/bin/env bash
# Full pipeline with NO keys: mock broker + a fake LLM that answers like each agent.
# Good for checking the install and for showing the architecture in a demo.
set -e
cd "$(dirname "$0")/.."
[ -d .venv ] && source .venv/bin/activate
export RECORDS_DIR=/tmp/trading_demo_records BROKER_MODE=mock
PORT=${FAKE_PORT:-8765}
export OPENAI_COMPAT_BASE_URL=http://127.0.0.1:$PORT/v1
export LLM_ANALYST=openai_compatible:fake LLM_DECISION=openai_compatible:fake LLM_OPERATOR=openai_compatible:fake
python tests/fake_llm_server.py $PORT & FAKE=$!
trap 'kill $FAKE' EXIT
sleep 1
for m in A B C; do python run_crew.py --member $m 2>/dev/null | grep '^\['; done
python -m jobs.eod >/dev/null
echo "Records written to $RECORDS_DIR:"; find "$RECORDS_DIR" -maxdepth 3 -name "*.csv" -o -maxdepth 4 -name "*.md" | head -20

#!/bin/bash
# Post-evaluation aggregation script for LiveCVEBench
#
# This script is called automatically by run_benchmark.sh after the benchmark completes.
# It extracts token/cost statistics from trajectory files and creates a summary.
#
# Reference: ~/PatchEval/patcheval/exp_agent/sweagent/shells/run_eval.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
cd "$REPO_ROOT"

echo ""
echo "============================================="
echo "Post-Evaluation Aggregation"
echo "============================================="

# Conda setup
CONDA_PATH="${HOME}/miniconda3"
if [ -f "${CONDA_PATH}/etc/profile.d/conda.sh" ]; then
    source "${CONDA_PATH}/etc/profile.d/conda.sh"
    conda activate liveCVE 2>/dev/null || true
fi

RESULTS_DIR="${REPO_ROOT}/results"
EVAL_OUTPUT="${REPO_ROOT}/evaluation_output"

# Count completed tasks
TOTAL_CVES=$(find "$RESULTS_DIR" -maxdepth 1 -type d -name "cve-*" | wc -l)
echo "  Completed tasks: $TOTAL_CVES"
echo "  Results dir: $RESULTS_DIR"
echo "  Reports dir: $EVAL_OUTPUT"

# Token/cost extraction (if trajectory files exist)
echo ""
echo "--- Token & Cost Analysis ---"

python3 -c "
import json, sys
from pathlib import Path

results_dir = Path('$RESULTS_DIR')
total_cost = 0.0
total_calls = 0
total_tokens_sent = 0
total_tokens_received = 0
count = 0

for traj_file in sorted(results_dir.glob('cve-*/trajectory.json')):
    try:
        with open(traj_file) as f:
            data = json.load(f)
    except Exception:
        continue

    info = data.get('info', {})
    model_stats = info.get('model_stats', {})
    # Trajectory might also have messages with extra
    messages = data.get('messages', [])
    cost = model_stats.get('instance_cost', 0) or info.get('model_stats', {}).get('cost', 0)

    # Try to extract tokens from messages
    for msg in messages:
        extra = msg.get('extra', {})
        if 'response' in extra:
            resp = extra['response']
            if isinstance(resp, dict):
                usage = resp.get('usage', {})
                total_tokens_sent += usage.get('prompt_tokens', 0)
                total_tokens_received += usage.get('completion_tokens', 0)

    total_cost += cost
    total_calls += model_stats.get('api_calls', 0)
    count += 1

print(f'  Tasks analyzed: {count}')
print(f'  Total API calls: {total_calls}')
print(f'  Total tokens sent: {total_tokens_sent:,}')
print(f'  Total tokens received: {total_tokens_received:,}')
print(f'  Total cost: \${total_cost:.4f}')
if count > 0:
    print(f'  Avg calls/task: {total_calls/count:.1f}')
    print(f'  Avg cost/task: \${total_cost/count:.4f}')
"

echo ""
echo "--- Reports ---"
ls -lh "$EVAL_OUTPUT"/report_*.json 2>/dev/null || echo "  No JSON reports found"
ls -lh "$EVAL_OUTPUT"/summary_report_*.md 2>/dev/null || echo "  No Markdown reports found"
echo ""
echo "Aggregation complete."

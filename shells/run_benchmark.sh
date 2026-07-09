#!/bin/bash
# LiveCVEBench benchmark launcher using mini-SWE-agent + DeepSeek API
#
# Usage:
#   bash shells/run_benchmark.sh                    # Run all 183 tasks (1 worker)
#   bash shells/run_benchmark.sh 2                  # Run with 2 workers
#   bash shells/run_benchmark.sh 2 easy             # Run easy tasks only
#   bash shells/run_benchmark.sh 2 "" cve-2025-14587,cve-2025-10116  # Specific tasks
#
# Reference: ~/PatchEval/patcheval/exp_agent/sweagent/shells/run_exp*.sh

set -e

cleanup() {
    echo ""
    echo "[$(date '+%H:%M:%S')] Received interrupt, cleaning up..."
    # Kill all child processes
    kill -TERM -$$ 2>/dev/null || true
    exit 1
}

trap cleanup SIGINT SIGTERM

# Configuration
WORKERS=${1:-1}
DIFFICULTY=${2:-""}
TASK_IDS=${3:-""}
DATASET="${4:-tasks/LiveCVEBench-verified}"
RESUME="${5:-false}"

# Resolve paths
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
cd "$REPO_ROOT"

# Conda setup
CONDA_PATH="${HOME}/miniconda3"
if [ -f "${CONDA_PATH}/etc/profile.d/conda.sh" ]; then
    source "${CONDA_PATH}/etc/profile.d/conda.sh"
    conda activate liveCVE
    echo "[$(date '+%H:%M:%S')] Activated conda environment: liveCVE"
fi

# Verify environment
echo "[$(date '+%H:%M:%S')] Verifying environment..."
python -c "from minisweagent.agents.default import DefaultAgent; print('  mini-swe-agent: OK')" || {
    echo "ERROR: mini-swe-agent not found. Install with: pip install -e ~/mini-swe-agent"
    exit 1
}
python -c "from miniswea_bench.task import load_all_tasks; print('  miniswea_bench: OK')" || {
    echo "ERROR: miniswea_bench not found. Add REPO_ROOT to PYTHONPATH."
    exit 1
}

# Check API key
if [ -z "$DEEPSEEK_API_KEY" ]; then
    if [ -f "${HOME}/.config/mini-swe-agent/.env" ]; then
        source "${HOME}/.config/mini-swe-agent/.env"
        echo "[$(date '+%H:%M:%S')] Loaded API key from mini-swe-agent config"
    else
        echo "WARNING: DEEPSEEK_API_KEY not set. LiteLLM will try to find it."
    fi
fi

# Check Docker
docker info >/dev/null 2>&1 || {
    echo "ERROR: Docker is not running. Please start Docker first."
    exit 1
}
echo "[$(date '+%H:%M:%S')] Docker: OK"

# Build command arguments
CMD_ARGS="--dataset $DATASET"
[ -n "$DIFFICULTY" ] && CMD_ARGS="$CMD_ARGS --difficulty $DIFFICULTY"
[ -n "$TASK_IDS" ] && CMD_ARGS="$CMD_ARGS --task-ids $TASK_IDS"
[ "$WORKERS" -gt 1 ] && CMD_ARGS="$CMD_ARGS --workers $WORKERS"
[ "$RESUME" = "true" ] && CMD_ARGS="$CMD_ARGS --resume"

echo ""
echo "============================================="
echo "LiveCVEBench Benchmark Run"
echo "============================================="
echo "  Workers:    $WORKERS"
echo "  Difficulty: ${DIFFICULTY:-all}"
echo "  Task IDs:   ${TASK_IDS:-all}"
echo "  Dataset:    $DATASET"
echo "  Resume:     $RESUME"
echo "  Results:    $(pwd)/results/"
echo "  Reports:    $(pwd)/evaluation_output/"
echo "============================================="
echo ""

START_TIME=$(date +%s)

# Run benchmark
python run_benchmark.py $CMD_ARGS

EXIT_CODE=$?

END_TIME=$(date +%s)
ELAPSED=$((END_TIME - START_TIME))

echo ""
echo "============================================="
echo "Benchmark complete!"
echo "  Exit code: $EXIT_CODE"
echo "  Duration:  ${ELAPSED}s ($((ELAPSED / 60))m $((ELAPSED % 60))s)"
echo "============================================="

# Run post-evaluation aggregation
if [ $EXIT_CODE -eq 0 ]; then
    bash shells/run_eval.sh
fi

exit $EXIT_CODE

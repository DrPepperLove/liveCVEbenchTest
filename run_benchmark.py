#!/usr/bin/env python3
"""Convenience entry point for running the LiveCVEBench benchmark.

Usage:
    python run_benchmark.py --dataset tasks/LiveCVEBench-verified
    python run_benchmark.py --dataset tasks/LiveCVEBench-verified --task-ids cve-2025-14587
    python run_benchmark.py --dataset tasks/LiveCVEBench-verified --difficulty easy --workers 2
"""

import sys
from pathlib import Path

# Ensure the repo root is on the path
sys.path.insert(0, str(Path(__file__).resolve().parent))

from miniswea_bench.cli import main

if __name__ == "__main__":
    main()

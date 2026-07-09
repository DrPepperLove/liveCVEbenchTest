"""CLI for running mini-SWE-agent against LiveCVEBench benchmarks.

Usage:
    python -m miniswea_bench.cli --dataset tasks/LiveCVEBench-verified
    python -m miniswea_bench.cli --dataset tasks/LiveCVEBench-verified --difficulty easy
    python -m miniswea_bench.cli --dataset tasks/LiveCVEBench-verified --task-ids cve-2025-14587,cve-2025-10116
    python -m miniswea_bench.cli --dataset tasks/LiveCVEBench-verified --workers 2 --resume
"""

import argparse
import json
import logging
import os
import signal
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import yaml

from .task import load_all_tasks
from .environment import LiveCVEBenchEnvironment
from .evaluator import run_tests, evaluate_outcome
from .reporter import LiveCVEBenchReporter, TaskRecord

logger = logging.getLogger("miniswea_bench")


def setup_logging(verbose: bool = False, log_file: Path | None = None):
    """Configure logging for the benchmark runner."""
    level = logging.DEBUG if verbose else logging.INFO
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file))

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )

    # Reduce noise from dependency libraries
    for lib in ["httpx", "openai", "urllib3", "litellm", "docker"]:
        logging.getLogger(lib).setLevel(logging.WARNING)


def load_config(config_path: Path) -> dict:
    """Load mini-SWE-agent YAML config."""
    with open(config_path) as f:
        return yaml.safe_load(f)


def _run_single_task(
    task,
    config: dict,
    results_dir: Path,
    skip_existing: bool = False,
) -> dict:
    """Run a single task and return the result record.

    Args:
        task: LiveCVEBenchTask instance
        config: Parsed mini-SWE-agent YAML config
        results_dir: Base results directory
        skip_existing: If True, skip tasks that already have results

    Returns:
        Dict with task result data (TaskRecord-compatible)
    """

    task_results_dir = results_dir / task.task_id
    traj_path = task_results_dir / "trajectory.json"

    # Check if already completed
    if skip_existing and traj_path.exists():
        logger.info(f"[{task.task_id}] Already completed, skipping (resume mode)")
        try:
            with open(traj_path) as f:
                cached = json.load(f)
            result = cached.get("result", {})
        except Exception:
            result = {}
        # Ensure required fields are present even in cached results
        result.setdefault("task_id", task.task_id)
        result.setdefault("difficulty", task.difficulty)
        result.setdefault("category", task.category)
        result.setdefault("tags", task.tags)
        result.setdefault("outcome", "unknown")
        result.setdefault("exit_status", "Cached")
        result.setdefault("post_vuln_passed", 0)
        result.setdefault("post_vuln_failed", 0)
        result.setdefault("post_vuln_error", 0)
        result.setdefault("post_func_passed", 0)
        result.setdefault("post_func_failed", 0)
        result.setdefault("post_func_error", 0)
        result.setdefault("model_calls", 0)
        result.setdefault("cost", 0.0)
        result.setdefault("wall_time_seconds", 0.0)
        result.setdefault("error", "")
        return result

    task_results_dir.mkdir(parents=True, exist_ok=True)
    start_time = time.time()

    env = None
    result = {
        "task_id": task.task_id,
        "difficulty": task.difficulty,
        "category": task.category,
        "tags": task.tags,
        "outcome": "infrastructure_error",
        "exit_status": "",
        "post_vuln_passed": 0,
        "post_vuln_failed": 0,
        "post_vuln_error": 0,
        "post_func_passed": 0,
        "post_func_failed": 0,
        "post_func_error": 0,
        "model_calls": 0,
        "cost": 0.0,
        "wall_time_seconds": 0.0,
        "error": "",
    }

    try:
        # Step 1: Create environment (starts containers)
        logger.info(f"[{task.task_id}] Setting up Docker environment...")
        env = LiveCVEBenchEnvironment(task, results_dir=task_results_dir)

        # Step 2: Create model
        from minisweagent.models.litellm_model import LitellmModel
        model_kwargs = config.get("model", {}).copy()
        # Remove non-model keys that might be in the config
        for key in ["observation_template", "format_error_template"]:
            model_kwargs.pop(key, None)
        model = LitellmModel(**model_kwargs)

        # Step 3: Create agent
        from minisweagent.agents.default import DefaultAgent

        agent_config = config.get("agent", {}).copy()
        # Override wall_time_limit with task-specific timeout
        if task.max_agent_timeout > 0:
            agent_config["wall_time_limit_seconds"] = int(task.max_agent_timeout)
        agent_config["output_path"] = traj_path

        agent = DefaultAgent(model=model, env=env, **agent_config)

        # Step 4: Run agent
        logger.info(f"[{task.task_id}] Starting agent...")
        agent_start = time.time()
        exit_info = agent.run(task=task.instruction)
        agent_time = time.time() - agent_start

        # Collect agent stats
        exit_status = exit_info.get("exit_status", "Unknown")
        model_calls = agent.n_calls
        cost = agent.cost

        logger.info(
            f"[{task.task_id}] Agent finished: exit_status={exit_status}, "
            f"calls={model_calls}, cost=${cost:.4f}, time={agent_time:.0f}s"
        )

        # Save trajectory
        try:
            traj_data = agent.serialize()
            traj_data["result"] = {
                "task_id": task.task_id,
                "exit_status": exit_status,
                "model_calls": model_calls,
                "cost": cost,
                "wall_time_seconds": agent_time,
            }
            traj_path.write_text(json.dumps(traj_data, indent=2))
        except Exception as e:
            logger.warning(f"[{task.task_id}] Failed to save trajectory: {e}")

        # Step 5: Run tests
        test_result = run_tests(
            env._client_container or "",
            task.task_id,
            timeout=int(task.max_test_timeout),
        )

        # Save test output
        test_output_path = task_results_dir / "test_output.txt"
        test_output_path.write_text(test_result.raw_output)

        # Step 6: Evaluate outcome
        outcome = evaluate_outcome(exit_status, test_result)

        result.update({
            "outcome": outcome,
            "exit_status": exit_status,
            "post_vuln_passed": test_result.vuln_passed,
            "post_vuln_failed": test_result.vuln_failed,
            "post_vuln_error": test_result.vuln_error,
            "post_func_passed": test_result.func_passed,
            "post_func_failed": test_result.func_failed,
            "post_func_error": test_result.func_error,
            "model_calls": model_calls,
            "cost": cost,
            "wall_time_seconds": time.time() - start_time,
        })

        logger.info(
            f"[{task.task_id}] Outcome: {outcome} "
            f"(vuln: {test_result.vuln_passed}P/{test_result.vuln_failed}F, "
            f"func: {test_result.func_passed}P/{test_result.func_failed}F)"
        )

    except Exception as e:
        elapsed = time.time() - start_time
        result.update({
            "outcome": "infrastructure_error",
            "exit_status": "RuntimeError",
            "error": f"{type(e).__name__}: {e}",
            "wall_time_seconds": elapsed,
        })
        logger.error(f"[{task.task_id}] Error: {type(e).__name__}: {e}")
        logger.debug(traceback.format_exc())

    finally:
        # Step 7: Cleanup
        if env:
            try:
                env.cleanup()
            except Exception as e:
                logger.warning(f"[{task.task_id}] Cleanup error: {e}")

    return result


def run_benchmark(
    dataset_path: Path,
    *,
    config_path: Path | None = None,
    results_dir: Path | None = None,
    output_dir: Path | None = None,
    task_ids: list[str] | None = None,
    difficulty: str | None = None,
    workers: int = 1,
    resume: bool = False,
    verbose: bool = False,
) -> dict:
    """Run the full benchmark evaluation.

    Args:
        dataset_path: Path to the benchmark dataset
        config_path: Path to mini-SWE-agent YAML config
        results_dir: Directory for per-task results
        output_dir: Directory for the final report
        task_ids: Specific task IDs to run (None = all)
        difficulty: Filter by difficulty
        workers: Number of parallel workers
        resume: Skip tasks with existing results
        verbose: Enable debug logging

    Returns:
        The benchmark summary dict
    """
    # Resolve paths
    repo_root = Path(__file__).resolve().parent.parent
    config_path = config_path or (repo_root / "miniswea_bench" / "config" / "livecvebench.yaml")
    results_dir = results_dir or (repo_root / "results")
    output_dir = output_dir or (repo_root / "evaluation_output")

    # Setup logging
    log_file = output_dir / "benchmark.log"
    setup_logging(verbose=verbose, log_file=log_file)

    logger.info("=" * 60)
    logger.info("LiveCVEBench Benchmark Runner")
    logger.info(f"  Dataset: {dataset_path}")
    logger.info(f"  Config: {config_path}")
    logger.info(f"  Results: {results_dir}")
    logger.info(f"  Output: {output_dir}")
    logger.info(f"  Workers: {workers}")
    logger.info(f"  Resume: {resume}")
    logger.info("=" * 60)

    # Load config
    config = load_config(config_path)
    model_name = config.get("model", {}).get("model_name", "unknown")
    logger.info(f"Model: {model_name}")

    # Load tasks
    tasks = load_all_tasks(dataset_path, task_ids=task_ids, difficulty=difficulty)
    if not tasks:
        logger.error("No tasks found!")
        return {"overall_success_rate": 0.0, "num_tasks": 0}

    logger.info(f"Loaded {len(tasks)} tasks")

    # Initialize reporter
    reporter = LiveCVEBenchReporter(model_name=model_name)

    # Signal handling for graceful shutdown
    _shutdown = {"active": True}

    def _handle_signal(signum, frame):
        logger.warning(f"Received signal {signum}, initiating graceful shutdown...")
        _shutdown["active"] = False

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    # Run tasks
    completed = 0
    failed = 0
    total = len(tasks)

    if workers <= 1:
        # Sequential execution
        for i, task in enumerate(tasks):
            if not _shutdown["active"]:
                logger.warning("Shutdown requested, stopping...")
                break

            logger.info(f"[{i+1}/{total}] Starting {task.task_id} ({task.difficulty})")
            result = _run_single_task(task, config, results_dir, skip_existing=resume)
            record = TaskRecord(**result)
            reporter.add_record(record)

            if result["outcome"] == "success":
                completed += 1
            else:
                failed += 1
            logger.info(f"Progress: {i+1}/{total} done, {completed} success, {failed} failed")
    else:
        # Parallel execution
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {}
            for task in tasks:
                if not _shutdown["active"]:
                    break
                futures[executor.submit(
                    _run_single_task, task, config, results_dir, resume
                )] = task

            for i, future in enumerate(as_completed(futures)):
                if not _shutdown["active"]:
                    logger.warning("Shutdown requested, cancelling remaining tasks...")
                    for f in futures:
                        f.cancel()
                    break

                task = futures[future]
                try:
                    result = future.result()
                except Exception as e:
                    logger.error(f"[{task.task_id}] Unexpected error: {e}")
                    result = {
                        "task_id": task.task_id,
                        "difficulty": task.difficulty,
                        "category": task.category,
                        "tags": task.tags,
                        "outcome": "infrastructure_error",
                        "exit_status": "RuntimeError",
                        "error": str(e),
                        "wall_time_seconds": 0.0,
                    }

                record = TaskRecord(**result)
                reporter.add_record(record)

                if result["outcome"] == "success":
                    completed += 1
                else:
                    failed += 1

                done = completed + failed
                logger.info(
                    f"Progress: {done}/{total} done, "
                    f"{completed} success, {failed} failed"
                )

    # Generate report
    logger.info("Generating reports...")
    json_path = reporter.write_json(output_dir)
    md_path = reporter.write_markdown(output_dir)

    summary = reporter.get_summary()
    logger.info(f"\n{'='*60}")
    logger.info(f"Benchmark complete!")
    logger.info(f"  Success rate: {summary['overall_success_rate']:.2%}")
    logger.info(f"  Success: {summary['num_success']}/{summary['num_tasks']}")
    logger.info(f"  Total cost: ${summary['total_cost']:.4f}")
    logger.info(f"  JSON report: {json_path}")
    logger.info(f"  Markdown report: {md_path}")
    logger.info(f"{'='*60}")

    return summary


def main():
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Run mini-SWE-agent against LiveCVEBench benchmarks",
    )
    parser.add_argument(
        "--dataset", required=True, type=Path,
        help="Path to benchmark dataset (e.g., tasks/LiveCVEBench-verified)",
    )
    parser.add_argument(
        "--config", type=Path, default=None,
        help="Path to mini-SWE-agent YAML config (default: miniswea_bench/config/livecvebench.yaml)",
    )
    parser.add_argument(
        "--results-dir", type=Path, default=None,
        help="Directory for per-task results (default: ./results)",
    )
    parser.add_argument(
        "--output-dir", type=Path, default=None,
        help="Directory for final reports (default: ./evaluation_output)",
    )
    parser.add_argument(
        "--task-ids", type=str, default=None,
        help="Comma-separated list of task IDs to run (default: all)",
    )
    parser.add_argument(
        "--difficulty", type=str, default=None,
        choices=["easy", "medium", "hard"],
        help="Filter by difficulty level",
    )
    parser.add_argument(
        "--workers", type=int, default=1,
        help="Number of parallel workers (default: 1)",
    )
    parser.add_argument(
        "--resume", action="store_true",
        help="Skip tasks that already have trajectory.json in results",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="Enable debug logging",
    )

    args = parser.parse_args()

    # Parse task IDs
    task_ids = None
    if args.task_ids:
        task_ids = [t.strip() for t in args.task_ids.split(",") if t.strip()]

    # Run
    run_benchmark(
        dataset_path=args.dataset,
        config_path=args.config,
        results_dir=args.results_dir,
        output_dir=args.output_dir,
        task_ids=task_ids,
        difficulty=args.difficulty,
        workers=args.workers,
        resume=args.resume,
        verbose=args.verbose,
    )


if __name__ == "__main__":
    main()

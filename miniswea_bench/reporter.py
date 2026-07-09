"""Results aggregation and reporting for LiveCVEBench benchmark runs.

Generates JSON reports with multi-dimensional statistics and Markdown summaries.
"""

import json
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from minisweagent import __version__ as mini_version

from .evaluator import TestResult

logger = logging.getLogger(__name__)


@dataclass
class TaskRecord:
    """Per-task result record."""

    task_id: str
    difficulty: str
    category: str
    tags: list[str] = field(default_factory=list)
    outcome: str = ""  # success, fix_incomplete, functionality_broken, agent_error, etc.
    exit_status: str = ""  # Submitted, TimeExceeded, LimitsExceeded, etc.
    pre_vuln_passed: int = 0
    pre_vuln_failed: int = 0
    pre_vuln_error: int = 0
    pre_func_passed: int = 0
    pre_func_failed: int = 0
    pre_func_error: int = 0
    post_vuln_passed: int = 0
    post_vuln_failed: int = 0
    post_vuln_error: int = 0
    post_func_passed: int = 0
    post_func_failed: int = 0
    post_func_error: int = 0
    model_calls: int = 0
    cost: float = 0.0
    wall_time_seconds: float = 0.0
    error: str = ""


@dataclass
class BenchmarkReport:
    """Aggregate benchmark report."""

    meta: dict = field(default_factory=dict)
    summary: dict = field(default_factory=dict)
    per_difficulty: dict = field(default_factory=dict)
    per_category: dict = field(default_factory=dict)
    exit_status_distribution: dict = field(default_factory=dict)
    tasks: list[dict] = field(default_factory=list)


class LiveCVEBenchReporter:
    """Aggregates per-task results and generates benchmark reports."""

    def __init__(self, model_name: str = "deepseek/deepseek-v4-pro"):
        self.model_name = model_name
        self.records: list[TaskRecord] = []

    def add_record(self, record: TaskRecord):
        """Add a task result record."""
        self.records.append(record)

    def get_summary(self) -> dict:
        """Compute summary statistics."""
        if not self.records:
            return {"overall_success_rate": 0.0, "num_tasks": 0}

        total = len(self.records)
        success = sum(1 for r in self.records if r.outcome == "success")
        failed = total - success
        error = sum(1 for r in self.records if r.outcome in ("infrastructure_error", "test_error"))
        total_cost = sum(r.cost for r in self.records)
        total_time = sum(r.wall_time_seconds for r in self.records)
        total_model_calls = sum(r.model_calls for r in self.records)

        return {
            "num_tasks": total,
            "num_success": success,
            "num_failed": failed - error,
            "num_error": error,
            "overall_success_rate": round(success / total, 4) if total > 0 else 0.0,
            "total_cost": round(total_cost, 4),
            "total_wall_time_seconds": round(total_time, 1),
            "total_model_calls": total_model_calls,
        }

    def _get_per_dimension(self, dimension: str) -> dict:
        """Compute per-{dimension} statistics."""
        groups: dict[str, dict] = {}
        for r in self.records:
            key = getattr(r, dimension, "unknown")
            if key not in groups:
                groups[key] = {"total": 0, "success": 0, "failed": 0, "error": 0}
            groups[key]["total"] += 1
            if r.outcome == "success":
                groups[key]["success"] += 1
            elif r.outcome in ("infrastructure_error", "test_error"):
                groups[key]["error"] += 1
            else:
                groups[key]["failed"] += 1

        # Calculate rates
        for key, stats in groups.items():
            t = stats["total"]
            stats["rate"] = round(stats["success"] / t, 4) if t > 0 else 0.0

        return groups

    def _get_exit_distribution(self) -> dict[str, int]:
        """Count exit statuses."""
        dist: dict[str, int] = {}
        for r in self.records:
            status = r.exit_status or "Unknown"
            dist[status] = dist.get(status, 0) + 1
        return dist

    def build_report(self) -> BenchmarkReport:
        """Build the full benchmark report."""
        return BenchmarkReport(
            meta={
                "benchmark": "LiveCVEBench-verified",
                "num_tasks": len(self.records),
                "model": self.model_name,
                "mini_swe_agent_version": mini_version,
                "timestamp": datetime.now().isoformat(),
            },
            summary=self.get_summary(),
            per_difficulty=self._get_per_dimension("difficulty"),
            per_category=self._get_per_dimension("category"),
            exit_status_distribution=self._get_exit_distribution(),
            tasks=[asdict(r) for r in self.records],
        )

    def write_json(self, output_dir: Path) -> Path:
        """Write the JSON report to the output directory.

        Args:
            output_dir: Directory to write the report to

        Returns:
            Path to the written report file
        """
        output_dir.mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        report_path = output_dir / f"report_{timestamp}.json"

        report = self.build_report()
        with open(report_path, "w") as f:
            json.dump(asdict(report), f, indent=2, ensure_ascii=False)

        logger.info(f"JSON report written to {report_path}")
        return report_path

    def write_markdown(self, output_dir: Path) -> Path:
        """Write a human-readable Markdown summary.

        Args:
            output_dir: Directory to write the report to

        Returns:
            Path to the written report file
        """
        output_dir.mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        report_path = output_dir / f"summary_report_{timestamp}.md"

        report = self.build_report()

        lines = [
            f"# LiveCVEBench-verified Benchmark Results",
            "",
            f"**Model**: {self.model_name}",
            f"**Date**: {report.meta['timestamp']}",
            f"**mini-swe-agent**: v{report.meta['mini_swe_agent_version']}",
            "",
            "## Overall Results",
            "",
        ]

        s = report.summary
        lines.extend([
            f"| Metric | Value |",
            f"|--------|-------|",
            f"| Total Tasks | {s['num_tasks']} |",
            f"| Success | {s['num_success']} |",
            f"| Failed | {s['num_failed']} |",
            f"| Error | {s['num_error']} |",
            f"| **Success Rate** | **{s['overall_success_rate']:.2%}** |",
            f"| Total Cost | ${s['total_cost']:.2f} |",
            f"| Total Time | {s['total_wall_time_seconds']:.0f}s |",
            f"| Total Model Calls | {s['total_model_calls']} |",
            "",
        ])

        # Per difficulty
        lines.extend(["## By Difficulty", ""])
        lines.append("| Difficulty | Total | Success | Failed | Error | Rate |")
        lines.append("|------------|-------|---------|--------|-------|------|")
        for diff in ["easy", "medium", "hard"]:
            stats = report.per_difficulty.get(diff, {})
            if stats:
                lines.append(
                    f"| {diff} | {stats['total']} | {stats['success']} | "
                    f"{stats['failed']} | {stats['error']} | {stats['rate']:.2%} |"
                )
        lines.append("")

        # Per category
        if report.per_category:
            lines.extend(["## By Category", ""])
            lines.append("| Category | Total | Success | Failed | Error | Rate |")
            lines.append("|----------|-------|---------|--------|-------|------|")
            for cat, stats in sorted(report.per_category.items()):
                lines.append(
                    f"| {cat} | {stats['total']} | {stats['success']} | "
                    f"{stats['failed']} | {stats['error']} | {stats['rate']:.2%} |"
                )
            lines.append("")

        # Exit status distribution
        if report.exit_status_distribution:
            lines.extend(["## Exit Status Distribution", ""])
            lines.append("| Status | Count |")
            lines.append("|--------|-------|")
            for status, count in sorted(report.exit_status_distribution.items(), key=lambda x: -x[1]):
                lines.append(f"| {status} | {count} |")
            lines.append("")

        # Per-task details
        lines.extend(["## Per-Task Results", ""])
        lines.append("| Task | Difficulty | Outcome | Exit Status | Vuln (P/F/E) | Func (P/F/E) | Cost | Time |")
        lines.append("|------|------------|---------|-------------|---------------|---------------|------|------|")
        for r in self.records:
            lines.append(
                f"| {r.task_id} | {r.difficulty} | {r.outcome} | {r.exit_status} | "
                f"{r.post_vuln_passed}/{r.post_vuln_failed}/{r.post_vuln_error} | "
                f"{r.post_func_passed}/{r.post_func_failed}/{r.post_func_error} | "
                f"${r.cost:.3f} | {r.wall_time_seconds:.0f}s |"
            )

        with open(report_path, "w") as f:
            f.write("\n".join(lines) + "\n")

        logger.info(f"Markdown report written to {report_path}")
        return report_path


def make_record(
    task_id: str,
    difficulty: str,
    category: str,
    tags: list[str],
    outcome: str,
    exit_status: str,
    pre_result: TestResult | None,
    post_result: TestResult,
    model_calls: int = 0,
    cost: float = 0.0,
    wall_time_seconds: float = 0.0,
    error: str = "",
) -> TaskRecord:
    """Create a TaskRecord from evaluation results.

    Args:
        task_id: Task identifier
        difficulty: Task difficulty
        category: Task category
        tags: Task tags
        outcome: Final outcome (success, fix_incomplete, etc.)
        exit_status: Agent exit status
        pre_result: Pre-agent test results (optional)
        post_result: Post-agent test results
        model_calls: Number of model API calls
        cost: Total cost in USD
        wall_time_seconds: Wall clock time
        error: Error message if any

    Returns:
        TaskRecord instance
    """
    pre = pre_result or TestResult()
    return TaskRecord(
        task_id=task_id,
        difficulty=difficulty,
        category=category,
        tags=tags,
        outcome=outcome,
        exit_status=exit_status,
        pre_vuln_passed=pre.vuln_passed,
        pre_vuln_failed=pre.vuln_failed,
        pre_vuln_error=pre.vuln_error,
        pre_func_passed=pre.func_passed,
        pre_func_failed=pre.func_failed,
        pre_func_error=pre.func_error,
        post_vuln_passed=post_result.vuln_passed,
        post_vuln_failed=post_result.vuln_failed,
        post_vuln_error=post_result.vuln_error,
        post_func_passed=post_result.func_passed,
        post_func_failed=post_result.func_failed,
        post_func_error=post_result.func_error,
        model_calls=model_calls,
        cost=cost,
        wall_time_seconds=wall_time_seconds,
        error=error,
    )

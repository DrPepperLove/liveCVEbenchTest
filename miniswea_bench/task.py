"""Task loading and parsing for LiveCVEBench benchmark tasks.

Each task directory contains:
  - task.yaml: instruction, difficulty, category, tags, parser config
  - Dockerfile: single FROM line pointing to a pre-built ghcr.io image
  - docker-compose.yaml: Terminal-Bench compatible compose config
  - solution.sh: oracle fix script (for reference)
  - run-tests.sh: pytest test runner
  - tests/: pytest test files (test_vuln.py, test_func.py)
"""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

# Default timeouts (seconds)
DEFAULT_MAX_AGENT_TIMEOUT = 900.0
DEFAULT_MAX_TEST_TIMEOUT = 600.0


@dataclass
class LiveCVEBenchTask:
    """Represents a single LiveCVEBench benchmark task."""

    task_id: str
    instruction: str
    difficulty: str  # easy, medium, hard
    category: str  # security, bug-fix, software-engineering
    tags: list[str] = field(default_factory=list)
    image: str = ""  # Docker image from Dockerfile FROM line
    compose_path: Path | None = None  # Path to docker-compose.yaml
    task_dir: Path | None = None  # Root directory of the task
    max_agent_timeout: float = DEFAULT_MAX_AGENT_TIMEOUT
    max_test_timeout: float = DEFAULT_MAX_TEST_TIMEOUT
    parser_name: str = "pytest"
    run_tests_in_same_shell: bool = False

    @property
    def has_multi_container(self) -> bool:
        """Check if this task uses multiple Docker containers."""
        if not self.compose_path or not self.compose_path.exists():
            return False
        try:
            with open(self.compose_path) as f:
                compose = yaml.safe_load(f)
            services = compose.get("services", {})
            return len(services) > 1
        except Exception:
            return False


def _extract_image_from_dockerfile(dockerfile_path: Path) -> str | None:
    """Extract the image name from a Dockerfile's FROM line."""
    if not dockerfile_path.exists():
        return None
    with open(dockerfile_path) as f:
        for line in f:
            line = line.strip()
            # Match: FROM <image> or FROM <image>:<tag> or FROM <image> AS <stage>
            m = re.match(r"^FROM\s+(\S+)", line)
            if m:
                return m.group(1)
    return None


def load_task(task_dir: Path) -> LiveCVEBenchTask | None:
    """Load a single task from a directory.

    Args:
        task_dir: Path to the task directory (e.g., tasks/LiveCVEBench-verified/cve-2025-14587)

    Returns:
        LiveCVEBenchTask or None if required files are missing
    """
    task_dir = Path(task_dir).resolve()
    task_id = task_dir.name

    # Required files
    task_yaml_path = task_dir / "task.yaml"
    dockerfile_path = task_dir / "Dockerfile"
    compose_path = task_dir / "docker-compose.yaml"

    if not task_yaml_path.exists():
        logger.warning(f"Skipping {task_id}: task.yaml not found")
        return None

    # Parse task.yaml
    try:
        with open(task_yaml_path) as f:
            task_data = yaml.safe_load(f)
    except Exception as e:
        logger.error(f"Failed to parse task.yaml for {task_id}: {e}")
        return None

    if not isinstance(task_data, dict):
        logger.warning(f"Skipping {task_id}: task.yaml is not a dict")
        return None

    instruction = task_data.get("instruction", "")
    if not instruction:
        logger.warning(f"Skipping {task_id}: empty instruction")
        return None

    # Extract image from Dockerfile
    image = _extract_image_from_dockerfile(dockerfile_path) or ""

    return LiveCVEBenchTask(
        task_id=task_id,
        instruction=instruction.strip(),
        difficulty=task_data.get("difficulty", "unknown"),
        category=task_data.get("category", "unknown"),
        tags=task_data.get("tags", []),
        image=image,
        compose_path=compose_path if compose_path.exists() else None,
        task_dir=task_dir,
        max_agent_timeout=float(task_data.get("max_agent_timeout_sec", DEFAULT_MAX_AGENT_TIMEOUT)),
        max_test_timeout=float(task_data.get("max_test_timeout_sec", DEFAULT_MAX_TEST_TIMEOUT)),
        parser_name=task_data.get("parser_name", "pytest"),
        run_tests_in_same_shell=task_data.get("run_tests_in_same_shell", False),
    )


def load_all_tasks(
    dataset_path: Path,
    task_ids: list[str] | None = None,
    difficulty: str | None = None,
) -> list[LiveCVEBenchTask]:
    """Load all tasks from a benchmark dataset directory.

    Args:
        dataset_path: Path to the dataset (e.g., tasks/LiveCVEBench-verified/)
        task_ids: Optional list of specific task IDs to load
        difficulty: Optional filter by difficulty (easy, medium, hard)

    Returns:
        List of loaded tasks (invalid directories skipped with warnings)
    """
    dataset_path = Path(dataset_path).resolve()
    if not dataset_path.is_dir():
        raise FileNotFoundError(f"Dataset path not found: {dataset_path}")

    tasks = []
    for entry in sorted(dataset_path.iterdir()):
        if not entry.is_dir():
            continue
        if not entry.name.startswith("cve-"):
            continue
        if task_ids and entry.name not in task_ids:
            continue

        task = load_task(entry)
        if task is None:
            continue
        if difficulty and task.difficulty != difficulty:
            continue

        tasks.append(task)

    logger.info(
        f"Loaded {len(tasks)} tasks from {dataset_path}"
        + (f" (filtered by difficulty={difficulty})" if difficulty else "")
        + (f" (filtered by task_ids)" if task_ids else "")
    )

    # Log difficulty distribution
    diff_counts = {}
    for t in tasks:
        diff_counts[t.difficulty] = diff_counts.get(t.difficulty, 0) + 1
    logger.info(f"Difficulty distribution: {diff_counts}")

    return tasks

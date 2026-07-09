"""Docker environment management for LiveCVEBench tasks.

Implements the mini-SWE-agent Environment protocol to provide a bash execution
environment inside a running LiveCVEBench Docker container.

Handles:
  - Single-container and multi-container (docker-compose) tasks
  - Terminal-Bench env var substitution
  - Container lifecycle (start, health check, cleanup)
  - Test file copying
"""

import logging
import os
import re
import shlex
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from .task import LiveCVEBenchTask

logger = logging.getLogger(__name__)

# Time to wait for containers to become healthy (seconds)
CONTAINER_START_TIMEOUT = 120
# Timeout for docker compose up (includes image pull + build)
COMPOSE_UP_TIMEOUT = 600
# Time between health check polls
HEALTH_CHECK_INTERVAL = 2


class LiveCVEBenchEnvironment:
    """Docker-based execution environment for a LiveCVEBench task.

    Implements the mini-SWE-agent Environment protocol (execute, get_template_vars,
    serialize) plus cleanup for resource management.
    """

    def __init__(
        self,
        task: LiveCVEBenchTask,
        *,
        results_dir: Path | None = None,
        logger: logging.Logger | None = None,
    ):
        """Initialize the environment for a task.

        Args:
            task: The task to set up the environment for
            results_dir: Directory for per-task logs/output
            logger: Logger instance
        """
        self.task = task
        self.logger = logger or logging.getLogger("minisweagent.environment")
        self.results_dir = results_dir or Path(f"results/{task.task_id}")

        # Generate unique identifiers for container/network isolation
        self._instance_id = uuid.uuid4().hex[:8]
        self._project_name = f"lcve-{task.task_id}-{self._instance_id}"
        self._container_name = f"lcve-{task.task_id}-{self._instance_id}"
        self._network_name = f"lcve-net-{self._instance_id}"

        # Paths for log volumes
        self._logs_host = self.results_dir / "logs"
        self._agent_logs_host = self.results_dir / "agent_logs"

        # Will be set after container starts
        self._client_container: str | None = None

        # Start everything
        self._setup_dirs()
        self._start_containers()

    # --- Public API (Environment protocol) ---

    def execute(self, action: dict, cwd: str = "", *, timeout: int | None = None) -> dict[str, Any]:
        """Execute a bash command in the client container.

        Args:
            action: Dict with 'command' key
            cwd: Working directory inside the container
            timeout: Command timeout in seconds (default: 60)

        Returns:
            Dict with 'output', 'returncode', 'exception_info' keys
        """
        command = action.get("command", "")
        if not self._client_container:
            return {
                "output": "",
                "returncode": -1,
                "exception_info": "Container not running",
            }

        timeout = timeout or 60
        cwd = cwd or "/"

        cmd = ["docker", "exec", "-w", cwd, self._client_container, "bash", "-lc", command]

        try:
            result = subprocess.run(
                cmd,
                text=True,
                timeout=timeout,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            output = {
                "output": result.stdout,
                "returncode": result.returncode,
                "exception_info": "",
            }
        except subprocess.TimeoutExpired as e:
            raw = e.stdout.decode("utf-8", errors="replace") if e.stdout else ""
            output = {
                "output": raw,
                "returncode": -1,
                "exception_info": f"Command timed out after {timeout}s",
            }
        except Exception as e:
            output = {
                "output": "",
                "returncode": -1,
                "exception_info": f"Execution error: {e}",
            }

        return output

    def get_template_vars(self, **kwargs) -> dict[str, Any]:
        """Return template variables for agent config rendering."""
        import platform

        return {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            "task_id": self.task.task_id,
            **kwargs,
        }

    def serialize(self) -> dict:
        """Serialize environment state for trajectory recording."""
        return {
            "info": {
                "config": {
                    "environment": {
                        "task_id": self.task.task_id,
                        "image": self.task.image,
                        "container_name": self._container_name,
                        "project_name": self._project_name,
                    },
                    "environment_type": f"{self.__class__.__module__}.{self.__class__.__name__}",
                }
            }
        }

    def cleanup(self):
        """Stop and remove all containers and networks for this task."""
        if self._client_container is None:
            return

        self.logger.info(f"Cleaning up environment for {self.task.task_id}")

        # Use docker compose down if we have a compose file
        if self.task.compose_path and self.task.compose_path.exists():
            self._docker_compose_down()

        # Force remove any remaining containers
        try:
            subprocess.run(
                f"docker rm -f {self._container_name} >/dev/null 2>&1",
                shell=True, timeout=10,
            )
        except Exception:
            pass

        # Remove network
        try:
            subprocess.run(
                f"docker network rm {self._network_name} >/dev/null 2>&1",
                shell=True, timeout=10,
            )
        except Exception:
            pass

        self._client_container = None
        self.logger.info(f"Cleanup complete for {self.task.task_id}")

    def __del__(self):
        """Ensure cleanup on garbage collection."""
        self.cleanup()

    # --- Internal methods ---

    def _setup_dirs(self):
        """Create host directories for volume mounts."""
        self._logs_host.mkdir(parents=True, exist_ok=True)
        self._agent_logs_host.mkdir(parents=True, exist_ok=True)

    def _get_tb_env_vars(self) -> dict[str, str]:
        """Generate Terminal-Bench environment variable substitutions."""
        return {
            "T_BENCH_TASK_DOCKER_CLIENT_IMAGE_NAME": self.task.image,
            "T_BENCH_TASK_DOCKER_CLIENT_CONTAINER_NAME": self._container_name,
            "T_BENCH_TEST_DIR": "/tests",
            "T_BENCH_TASK_LOGS_PATH": str(self._logs_host.resolve()),
            "T_BENCH_CONTAINER_LOGS_PATH": "/logs",
            "T_BENCH_TASK_AGENT_LOGS_PATH": str(self._agent_logs_host.resolve()),
            "T_BENCH_CONTAINER_AGENT_LOGS_PATH": "/agent_logs",
        }

    def _start_containers(self):
        """Start all Docker containers for the task."""
        if not self.task.image:
            raise RuntimeError(f"No Docker image specified for task {self.task.task_id}")

        # Pull image first
        self._pull_image(self.task.image)

        if self.task.compose_path and self.task.compose_path.exists():
            self._start_with_compose()
        else:
            self._start_single_container()

        # Copy tests into the container
        self._copy_tests()

    def _pull_image(self, image: str):
        """Pull a Docker image, with retry."""
        self.logger.info(f"Pulling image: {image}")
        for attempt in range(2):
            try:
                subprocess.run(
                    ["docker", "pull", image],
                    check=True, timeout=300,
                    stdout=subprocess.DEVNULL,
                )
                self.logger.info(f"Image pulled: {image}")
                return
            except subprocess.CalledProcessError as e:
                if attempt == 1:
                    raise RuntimeError(f"Failed to pull image {image}: {e}") from e
                self.logger.warning(f"Pull failed, retrying in 5s... ({e})")
                time.sleep(5)

    def _start_single_container(self):
        """Start a single Docker container directly (no compose)."""
        self.logger.info(f"Starting single container: {self._container_name}")

        # Create log dirs in container
        subprocess.run(
            ["docker", "run", "-d", "--name", self._container_name,
             "-v", f"{self._logs_host}:/logs",
             "-v", f"{self._agent_logs_host}:/agent_logs",
             "-e", f"TEST_DIR=/tests",
             self.task.image,
             "sleep", "2h"],
            check=True, timeout=60,
        )
        self._client_container = self._container_name
        self.logger.info(f"Container started: {self._client_container}")

    def _start_with_compose(self):
        """Start containers using docker-compose."""
        self.logger.info(f"Starting containers with compose: {self._project_name}")

        # Read original compose file
        with open(self.task.compose_path) as f:
            compose = f.read()

        # Substitute TB env vars
        for var, value in self._get_tb_env_vars().items():
            compose = compose.replace(f"${{{var}}}", value)

        # Remove 'build:' blocks for the client service only (we pull pre-built images).
        # Keep build blocks for auxiliary services (e.g., db with Dockerfile.db).
        compose = re.sub(
            r'    build:\n      dockerfile: Dockerfile\n',
            '',
            compose,
        )

        # Write temporary compose file in task directory so build contexts resolve.
        # Use a temp name to avoid conflicts with parallel runs.
        tmp_compose = self.task.task_dir / f"docker-compose-{self._instance_id}.yaml"
        with open(tmp_compose, "w") as f:
            f.write(compose)

        # Start all services. --project-directory ensures build contexts resolve
        # to the task directory (where Dockerfile.db etc. live).
        env = os.environ.copy()
        compose_cmd = [
            "docker", "compose", "-f", str(tmp_compose),
            "--project-directory", str(self.task.task_dir),
            "-p", self._project_name,
            "up", "-d",
        ]

        try:
            subprocess.run(
                compose_cmd + ["--wait"],
                check=True, timeout=COMPOSE_UP_TIMEOUT,
                env=env,
            )
        except subprocess.CalledProcessError:
            # Try without --wait (older docker compose versions)
            self.logger.warning("docker compose --wait failed, trying without...")
            subprocess.run(
                compose_cmd,
                check=True, timeout=COMPOSE_UP_TIMEOUT,
                env=env,
            )
            # Manual health check
            self._wait_for_ready()

        self._client_container = self._container_name
        self.logger.info(f"Compose containers started, client: {self._client_container}")

        # Clean up temp compose file
        try:
            tmp_compose.unlink()
        except Exception:
            pass

    def _docker_compose_down(self):
        """Stop and remove compose-managed containers."""
        # Need to reconstruct the temp compose or just use project name
        try:
            subprocess.run(
                f"docker compose -p {self._project_name} down --volumes --remove-orphans 2>/dev/null",
                shell=True, timeout=30,
            )
        except Exception:
            pass

    def _wait_for_ready(self, max_wait: int = CONTAINER_START_TIMEOUT):
        """Wait for containers to become healthy/ready."""
        self.logger.info(f"Waiting for container readiness (max {max_wait}s)...")

        # Check if container is running
        for _ in range(max_wait // HEALTH_CHECK_INTERVAL):
            try:
                result = subprocess.run(
                    ["docker", "inspect", "-f", "{{.State.Running}}", self._container_name],
                    capture_output=True, text=True, timeout=10,
                )
                if result.stdout.strip() == "true":
                    self.logger.info("Container is running")
                    # Give services a few more seconds to initialize
                    time.sleep(5)
                    return
            except Exception:
                pass
            time.sleep(HEALTH_CHECK_INTERVAL)

        raise RuntimeError(f"Container {self._container_name} did not become ready within {max_wait}s")

    def _copy_tests(self):
        """Copy test files from task directory into the container."""
        test_dir = self.task.task_dir / "tests"
        run_tests = self.task.task_dir / "run-tests.sh"

        if not test_dir.exists():
            self.logger.warning(f"No tests directory found at {test_dir}")
            return

        self.logger.info(f"Copying tests to container {self._client_container}")

        try:
            # Copy tests directory contents to /tests/
            subprocess.run(
                ["docker", "cp", str(test_dir) + "/.", f"{self._client_container}:/tests/"],
                check=True, timeout=30,
            )
        except subprocess.CalledProcessError as e:
            self.logger.error(f"Failed to copy tests: {e}")

        # Copy run-tests.sh to /tests/ (so cd $(dirname "$0") works correctly)
        if run_tests.exists():
            try:
                subprocess.run(
                    ["docker", "cp", str(run_tests), f"{self._client_container}:/tests/run-tests.sh"],
                    check=True, timeout=30,
                )
                # Make executable
                subprocess.run(
                    ["docker", "exec", self._client_container, "chmod", "+x", "/tests/run-tests.sh"],
                    check=True, timeout=10,
                )
            except subprocess.CalledProcessError as e:
                self.logger.error(f"Failed to copy run-tests.sh: {e}")

        self.logger.info("Test files copied successfully")

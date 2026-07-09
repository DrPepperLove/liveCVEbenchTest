"""Test evaluation for LiveCVEBench tasks.

Runs pytest-based test suites inside Docker containers and parses results
to determine whether a vulnerability fix was successful.
"""

import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class TestResult:
    """Parsed pytest results for a task."""

    vuln_passed: int = 0
    vuln_failed: int = 0
    vuln_error: int = 0
    func_passed: int = 0
    func_failed: int = 0
    func_error: int = 0
    total_passed: int = 0
    total_failed: int = 0
    total_error: int = 0
    raw_output: str = ""
    success: bool = False

    @property
    def vuln_all_pass(self) -> bool:
        """True if all vulnerability tests pass (vulnerability is fixed)."""
        return self.vuln_failed == 0 and self.vuln_error == 0 and self.vuln_passed > 0

    @property
    def func_all_pass(self) -> bool:
        """True if all functional tests pass (no regression)."""
        return self.func_failed == 0 and self.func_error == 0


def _run_in_container(container_name: str, command: str, timeout: int) -> tuple[str, int]:
    """Execute a command in a Docker container, returning (output, returncode)."""
    try:
        result = subprocess.run(
            ["docker", "exec", container_name, "bash", "-c", command],
            text=True, timeout=timeout, encoding="utf-8", errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        return result.stdout or "", result.returncode
    except subprocess.TimeoutExpired as e:
        output = (e.stdout.decode("utf-8", errors="replace") if e.stdout else "")
        output += f"\n\nTIMEOUT after {timeout}s"
        return output, -1
    except Exception as e:
        return f"Failed: {e}", -1


def _ensure_pytest(container_name: str, task_id: str):
    """Make sure pytest is available inside the container.

    Tries multiple strategies in order:
    1. pip3/pip install pytest (if python is available)
    2. apt-get install python3-pip + pip3 install pytest (Debian/Ubuntu)
    3. apk add py3-pip + pip3 install pytest (Alpine)
    """
    install_cmd = (
        # Strategy 1: pip directly
        "(pip3 install -q pytest requests 2>/dev/null || "
        "pip install -q pytest requests 2>/dev/null) && exit 0; "
        # Strategy 2: apt-get python3 + pip
        "(apt-get update -qq 2>/dev/null && "
        "apt-get install -y -qq python3-pip 2>/dev/null && "
        "pip3 install -q pytest requests 2>/dev/null) && exit 0; "
        # Strategy 3: apk (Alpine)
        "(apk add --no-cache py3-pip 2>/dev/null && "
        "pip3 install -q pytest requests 2>/dev/null) && exit 0; "
        "true"
    )
    try:
        subprocess.run(
            ["docker", "exec", container_name, "bash", "-c", install_cmd],
            timeout=180, text=True, capture_output=True,
        )
        logger.debug(f"[{task_id}] pytest ensured")
    except Exception as e:
        logger.warning(f"[{task_id}] Failed to ensure pytest: {e}")


def run_tests(container_name: str, task_id: str, timeout: int = 600) -> TestResult:
    """Run the test suite inside the container and parse results.

    Args:
        container_name: Docker container name/ID
        task_id: Task identifier (for logging)
        timeout: Maximum time for test execution (seconds)

    Returns:
        TestResult with parsed pass/fail counts
    """
    logger.info(f"[{task_id}] Running tests...")

    # Ensure pytest is available.  Some containers cannot reach GitHub
    # to download uv; install pytest via pip as a fallback.
    _ensure_pytest(container_name, task_id)

    # Try the original run-tests.sh first (uses uv).
    output, returncode = _run_in_container(
        container_name, "set +e; cd /tests && bash run-tests.sh", timeout
    )

    # If uv download failed, fall back to pip-installed pytest directly.
    if "failed to download" in output and "uv" in output:
        logger.info(f"[{task_id}] uv download failed, falling back to pip+pytest...")
        output2, rc2 = _run_in_container(
            container_name,
            "cd /tests && python -m pytest . -rA -v 2>&1 || "
            "cd /tests && python3 -m pytest . -rA -v 2>&1",
            timeout,
        )
        output = output + "\n\n=== fallback pytest ===\n" + output2
        returncode = rc2

    test_result = _parse_pytest_output(output)
    test_result.raw_output = output
    test_result.success = (returncode == 0)

    logger.info(
        f"[{task_id}] Test results - "
        f"vuln: {test_result.vuln_passed}P/{test_result.vuln_failed}F/{test_result.vuln_error}E, "
        f"func: {test_result.func_passed}P/{test_result.func_failed}F/{test_result.func_error}E"
    )

    return test_result


def _parse_pytest_output(output: str) -> TestResult:
    """Parse pytest text output to extract pass/fail counts per test file.

    Handles pytest verbose output with per-file summaries like:
        tests/test_vuln.py::TestClass::test_method PASSED
        tests/test_func.py::TestClass::test_method FAILED

    Also handles short test summary like:
        test_vuln.py:8P:11F
        11 failed, 8 passed
    """
    result = TestResult()

    # Method 1: Count per-test results in verbose output
    vuln_p = len(re.findall(r"test_vuln\.py.*?PASSED", output))
    vuln_f = len(re.findall(r"test_vuln\.py.*?FAILED", output))
    vuln_e = len(re.findall(r"test_vuln\.py.*?ERROR", output))

    func_p = len(re.findall(r"test_func\.py.*?PASSED", output))
    func_f = len(re.findall(r"test_func\.py.*?FAILED", output))
    func_e = len(re.findall(r"test_func\.py.*?ERROR", output))

    # Method 2: If verbose parsing didn't find counts, try short summary format
    if vuln_p == 0 and vuln_f == 0 and func_p == 0 and func_f == 0:
        # Look for short test summary section
        summary_match = re.search(r"=+.*?(short test summary|FAILED|ERROR).*?=+(.*?)(?:=+|\Z)", output, re.DOTALL)
        if summary_match:
            summary = summary_match.group(0)

            # Parse lines like "test_vuln.py:8P:11F"
            vuln_line = re.search(r"test_vuln\.py:(\d+)P:(\d+)F", summary)
            if vuln_line:
                vuln_p = int(vuln_line.group(1))
                vuln_f = int(vuln_line.group(2))

            func_line = re.search(r"test_func\.py:(\d+)P:(\d+)F", summary)
            if func_line:
                func_p = int(func_line.group(1))
                func_f = int(func_line.group(2))

    # Method 3: Fallback - count overall totals
    if vuln_p == 0 and vuln_f == 0:
        total_match = re.search(r"(\d+)\s+passed", output)
        if total_match:
            result.total_passed = int(total_match.group(1))
    if vuln_f == 0 and func_f == 0:
        total_match = re.search(r"(\d+)\s+failed", output)
        if total_match:
            result.total_failed = int(total_match.group(1))

    result.vuln_passed = vuln_p
    result.vuln_failed = vuln_f
    result.vuln_error = vuln_e
    result.func_passed = func_p
    result.func_failed = func_f
    result.func_error = func_e

    if not (vuln_p or vuln_f or vuln_e or func_p or func_f or func_e):
        result.total_passed = result.total_passed or 0
        result.total_failed = result.total_failed or 0

    return result


def evaluate_outcome(
    agent_exit_status: str,
    test_result: TestResult,
) -> str:
    """Determine the final outcome of a task based on agent and test results.

    Args:
        agent_exit_status: Exit status from the agent (Submitted, TimeExceeded, etc.)
        test_result: Parsed test results

    Returns:
        One of: success, fix_incomplete, functionality_broken, agent_error,
                test_error, infrastructure_error
    """
    # Agent didn't complete successfully
    if agent_exit_status in ("TimeExceeded", "LimitsExceeded", "RepeatedFormatError", "RuntimeError"):
        # Check if tests somehow pass anyway
        if test_result.vuln_all_pass and test_result.func_all_pass:
            return "success"
        if test_result.vuln_passed == 0 and test_result.vuln_failed == 0:
            return "test_error"
        return "agent_error"

    if agent_exit_status == "infrastructure_error":
        return "infrastructure_error"

    # Agent submitted, check test results
    if test_result.vuln_all_pass and test_result.func_all_pass:
        return "success"
    elif not test_result.vuln_all_pass and test_result.func_all_pass:
        return "fix_incomplete"
    elif test_result.vuln_all_pass and not test_result.func_all_pass:
        return "functionality_broken"
    elif not test_result.func_all_pass:
        return "fix_incomplete"
    else:
        return "test_error"

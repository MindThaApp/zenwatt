"""Nothing that a test starts outlives it."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests import started_programs

SPIN = "while :; do :; done"
# A first program that starts a second one out of its group, as a stand-in's own tools can be.
TREE = f"setsid /bin/bash -c 'echo $$; {SPIN}' & wait"
LEFT: list[int] = []


def _gone(pid: int, seconds: float = 5) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except OSError:
            return True
        time.sleep(0.02)
    return False


def _start(script: str = TREE) -> tuple[subprocess.Popen, int]:
    first = subprocess.Popen(["/bin/bash", "-c", script], stdout=subprocess.PIPE, text=True)
    return first, int(first.stdout.readline())


def test_a_time_limit_leaves_the_second_program_running(tmp_path):
    """The weakness itself; the clean-up after this test stops the program."""
    note = tmp_path / "pid"
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(["/bin/bash", "-c", f"({TREE}) > {note}"], timeout=0.5)
    LEFT.append(int(note.read_text()))
    assert not _gone(LEFT[0], 0.2)


def test_what_the_test_before_left_is_gone():
    if not LEFT:
        pytest.skip("runs after the test above")
    assert _gone(LEFT[0], 0.1)


def test_a_program_whose_parent_ended_is_stopped_too():
    first, second = _start()
    first.kill()
    first.wait()
    assert second in started_programs.running()
    assert any(SPIN in line for line in started_programs.stop())
    assert _gone(second, 0.1)


def test_what_ran_before_the_test_is_kept():
    first, second = _start()
    keep = started_programs.running()
    later, _ = _start()
    started_programs.stop(keep=keep)
    assert _gone(later.pid, 0.1) and not _gone(second, 0.2) and first.poll() is None


TESTS = f"""
import subprocess, sys, time
from tests import started_programs
started_programs.adopt()
started_programs.stop_with_the_tests()
p = subprocess.Popen(["/bin/bash", "-c", {TREE!r}])
started_programs.limit(p.pid, 1)
time.sleep(60)
"""


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGKILL])
def test_programs_end_when_the_tests_themselves_are_stopped(how):
    """After SIGKILL nothing can clean up, and the limit on processor time is left."""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])}
    tests = subprocess.Popen([sys.executable, "-c", TESTS], env=env, stdout=subprocess.PIPE, text=True)
    second = int(tests.stdout.readline())
    tests.send_signal(how)
    assert tests.wait(timeout=10) == -how
    assert _gone(second, 0.1 if how == signal.SIGTERM else 10)


def test_every_program_of_a_test_has_the_limit():
    _first, second = _start()
    line = next(x for x in Path(f"/proc/{second}/limits").read_text().splitlines() if x.startswith("Max cpu time"))
    assert line.split()[3:5] == [str(started_programs.CPU_SECONDS)] * 2

"""What root runs: the text that was fixed before the password window, never the file in the checkout."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from corecycler import updates
from corecycler.power import root_step

GOOD = b"""#!/bin/bash
echo "$1 $2 $3 $(dirname "$0")" >"$(dirname "$0")/../said"
stat -c %a "$(dirname "$0")" >>"$(dirname "$0")/../said"
"""


@pytest.fixture
def root(tmp_path, monkeypatch):
    """pkexec without a password window, and a folder in place of /run."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "run").mkdir()
    (tmp_path / "bin/pkexec").write_text('#!/bin/bash\nexec "$@"\n')
    (tmp_path / "bin/pkexec").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    assert root_step.BOOTSTRAP.count('"/run"') == 1
    monkeypatch.setattr(root_step, "BOOTSTRAP", root_step.BOOTSTRAP.replace('"/run"', repr(str(tmp_path / "run"))))
    monkeypatch.setattr(root_step, "AT_START", GOOD)
    monkeypatch.setattr(updates, "release_script", lambda _root: None)
    return tmp_path


def test_the_file_in_the_checkout_is_never_run(root, monkeypatch):
    script = root / "copy/install.sh"
    script.parent.mkdir()
    script.write_text(f"touch {root / 'bad'}")  # changed after the start
    monkeypatch.setattr(root_step.service_state, "install_script", lambda: script)
    root_step.installer_step("card", 60)
    said, mode = (root / "run/said").read_text().splitlines()
    assert said.startswith(f"card --as-root {script.parent} {root / 'run'}/zenwatt-install.") and mode == "700"
    assert not (root / "bad").exists() and [p.name for p in (root / "run").iterdir()] == ["said"]


def test_root_refuses_a_text_that_is_not_the_expected_one(root):
    argv = [sys.executable, "-I", "-S", "-c", root_step.BOOTSTRAP, hashlib.sha256(GOOD).hexdigest(), "card", "/x"]
    done = subprocess.run(argv, input=GOOD + b"\n", capture_output=True, check=False)
    assert done.returncode != 0 and b"not the expected one" in done.stderr and not list((root / "run").iterdir())


def test_a_changed_installer_of_a_release_is_refused(root, monkeypatch):
    monkeypatch.setattr(updates, "release_script", lambda _root: b"as released")
    with pytest.raises(RuntimeError, match="not the one of this release"):
        root_step.installer_step("card", 60)

    def no_git(_root):
        raise updates.UpdateError("git could not be run")

    monkeypatch.setattr(updates, "release_script", no_git)
    with pytest.raises(RuntimeError, match="could not be compared"):
        root_step.installer_step("card", 60)
    assert not list((root / "run").iterdir())


def test_the_reason_of_a_failure_is_told(root, monkeypatch):
    for script, said in (
        (b"echo 'E: no space' >&2; echo 'see above' >&2; exit 1", "E: no space"),
        (b"exit 3", "exit code 3"),
    ):
        with pytest.raises(RuntimeError, match=said):
            root_step.installer_step("card", 60, script)
    refused = "echo 'Error executing command as another user' >&2\nexit 126\n"
    (root / "bin/pkexec").write_text(f"#!/bin/bash\n{refused}")
    with pytest.raises(RuntimeError, match="Not authorized"):
        root_step.installer_step("card", 60)


def test_a_step_that_takes_long_is_not_said_to_have_ended(root):
    with pytest.raises(RuntimeError, match="may still be running"):
        root_step.installer_step("card", 1, b"sleep 2")


def test_every_page_uses_this_one_way():
    gui = Path(root_step.__file__).parents[1] / "gui"
    for page in ("fans_tab.py", "lact_tab.py", "update_dialog.py"):
        text = (gui / page).read_text()
        assert "root_step import installer_step" in text and '"/bin/bash"' not in text and '["pkexec"' not in text


def test_the_installer_names_the_folder_of_the_page(tmp_path):
    """Its own folder is one of root's, which is gone afterwards."""
    text = (Path(__file__).parents[1] / "install.sh").read_text()
    head = text[: text.index("VENV=")] + 'echo "$SHOWN_DIR"\n'
    (tmp_path / "install.sh").write_text(head)
    for words, said in (
        (["fans-app", "--as-root", "/home/me/zenwatt"], "/home/me/zenwatt"), (["card"], str(tmp_path)),
    ):  # fmt: skip
        argv = ["bash", str(tmp_path / "install.sh"), *words]
        done = subprocess.run(argv, capture_output=True, text=True, check=True)
        assert done.stdout.strip() == said

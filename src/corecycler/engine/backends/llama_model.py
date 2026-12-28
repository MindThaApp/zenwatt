"""The small default model for the llama-bench GPU load, fetched only on request.

The file goes to ~/models of the real user (the app may run under sudo). It is
downloaded to a ``.part`` file of its own, checked for the exact size and the
GGUF magic, then put in place without ever replacing an existing file.
"""

from __future__ import annotations

import contextlib
import os
import urllib.request
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

NAME = "qwen2.5-1.5b-instruct-q4_k_m.gguf"
TITLE = "Qwen2.5 1.5B Instruct Q4_K_M"
URL = "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf"
SIZE = 1_117_320_736
MAGIC = b"GGUF"
TIMEOUT_S = 30
CHUNK = 1 << 20


def model_dir() -> Path:
    from corecycler.config.paths import user_home

    return user_home() / "models"


def default_path() -> Path:
    return model_dir() / NAME


def is_valid(path: Path, size: int | None = None) -> bool:
    """The file has the expected size and starts with the GGUF magic."""
    try:
        if path.stat().st_size != (SIZE if size is None else size):
            return False
        with open(path, "rb") as f:
            return f.read(4) == MAGIC
    except OSError:
        return False


def _new_part(dest: Path) -> tuple[Path, object]:
    """Create a .part file that did not exist before (never reuse another's)."""
    n = 0
    while True:
        part = dest.with_name(dest.name + (".part" if n == 0 else f".{n}.part"))
        try:
            return part, open(part, "xb")
        except FileExistsError:
            n += 1


def _place(part: Path, dest: Path) -> None:
    """Give the finished file its name without replacing anything."""
    try:
        os.link(part, dest)  # fails instead of replacing a file that appeared meanwhile
    except FileExistsError:
        raise OSError(f"{dest} appeared during the download; it was left as it is") from None
    except OSError:
        # No hard links on this file system: rename, still never over an existing file.
        if dest.exists():
            raise OSError(f"{dest} appeared during the download; it was left as it is") from None
        part.rename(dest)
        return
    part.unlink()


def download(
    dest: Path | None = None,
    *,
    url: str = URL,
    size: int = SIZE,
    progress: Callable[[int, int], None] | None = None,
    opener: Callable[..., object] = urllib.request.urlopen,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    """Fetch the model to ``dest``. (ok, message). An existing valid file is
    kept and reported as ready; any other existing file is left alone."""
    from corecycler.config.paths import mkdir_for_user, rights_for

    dest = dest or default_path()
    if dest.exists():
        if is_valid(dest, size):
            return True, f"{dest} is already there"
        return False, f"{dest} exists and is not the expected model; it was left as it is"
    try:
        mkdir_for_user(dest.parent)
    except OSError as e:
        return False, f"Could not create {dest.parent}: {e}"
    try:
        with rights_for(dest):
            part, out = _new_part(dest)
    except OSError as e:
        return False, f"Could not write in {dest.parent}: {e}"
    try:
        got = 0
        with out, opener(url, timeout=TIMEOUT_S) as resp:
            while True:
                if cancelled is not None and cancelled():
                    raise OSError("cancelled")
                block = resp.read(CHUNK)
                if not block:
                    break
                got += len(block)
                if got > size:
                    raise OSError(f"the download is larger than the expected {size} bytes")
                out.write(block)
                if progress is not None:
                    progress(got, size)
        with rights_for(dest):
            if not is_valid(part, size):
                raise OSError(f"the download is not the expected model ({got} of {size} bytes, or not a GGUF file)")
            _place(part, dest)
    except Exception as e:  # noqa: BLE001 -- every failure removes only our own .part file
        with contextlib.suppress(OSError), rights_for(dest):
            part.unlink(missing_ok=True)
        return False, f"Download failed: {e}"
    return True, f"Downloaded {dest}"

"""Whether this copy of ZenWatt can build its window: ``python -P -m corecycler.start_check ROOT HOME``.

The Updates window runs it after it put another version in place. The window is built off-screen, with HOME as an
empty home folder. Nothing of the PC is touched: reading sensors and devices, starting programs, connecting to
services and writing outside HOME are refused, which ZenWatt takes for a PC without them. A frozen or crashed
start shows as no answer or an exit code.
"""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

# What describes the processor comes from the kernel's memory: looking there asks no hardware.
READABLE = ("/sys/devices/system/cpu/", "/sys/devices/system/node/")
CPU_FIGURES = ("cpufreq", "acpi_cppc", "cpuidle", "thermal_throttle", "power")
HARMLESS = {"/dev/null", "/dev/zero", "/dev/random", "/dev/urandom"}
WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
# The audit events of Python that change something, and which of their arguments are paths.
CHANGES = {
    "os.mkdir": (0,), "os.remove": (0,), "os.rmdir": (0,), "os.rename": (0, 1), "os.link": (0, 1),
    "os.symlink": (1,), "os.chmod": (0,), "os.chown": (0,), "os.truncate": (0,), "os.utime": (0,),
    "os.setxattr": (0,), "os.removexattr": (0,), "shutil.rmtree": (0,), "sqlite3.connect": (0,),
}  # fmt: skip
PROGRAMS = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.kill", "os.killpg", "pty.spawn"}
SERVICES = {"socket.connect", "socket.sendto", "socket.sendmsg", "socket.bind"}


def _path(value: object) -> str:
    """Absolute, or empty for a file that is open already."""
    if not isinstance(value, (str, bytes, os.PathLike)):
        return ""
    return os.path.realpath(os.fsdecode(value))


def _is_hardware(path: str) -> bool:
    if path.startswith("/sys/"):
        return not path.startswith(READABLE) or any(part in CPU_FIGURES for part in path.split("/"))
    return path.startswith("/dev/") and path not in HARMLESS


def refusal(home: str):
    """The audit hook that lets this process look at files and change only what is in *home*."""
    home = os.path.realpath(home)

    def refuse(what: str) -> None:
        raise PermissionError(errno.EACCES, "not during the start-up check", what)

    def absent(what: str) -> None:
        raise FileNotFoundError(errno.ENOENT, "not there during the start-up check", what)

    def outside(value: object) -> bool:
        path = _path(value)
        return bool(path) and path != home and not path.startswith(home + "/")

    def hook(event: str, args: tuple) -> None:
        if event == "open":
            path, _mode, flags = args
            name = _path(path)
            if _is_hardware(name):
                absent(name)
            if flags & WRITES and name not in HARMLESS and outside(path):
                refuse(name)
        elif event in CHANGES:
            for i in CHANGES[event]:
                if args[i] != ":memory:" and outside(args[i]):
                    refuse(_path(args[i]))
        elif event in PROGRAMS:
            absent(event)
        elif event in SERVICES:
            refuse(event)

    return hook


def main(root: str, home: str) -> None:
    for name in [n for n in os.environ if n.startswith(("XDG_", "SUDO_", "CORECYCLER_"))]:
        del os.environ[name]
    os.environ |= {"HOME": home, "QT_QPA_PLATFORM": "offscreen", "DBUS_SESSION_BUS_ADDRESS": "disabled:"}
    sys.dont_write_bytecode = True
    os.chdir(home)
    sys.addaudithook(refusal(home))

    import corecycler.main

    if not Path(corecycler.main.__file__).resolve().is_relative_to(Path(root).resolve()):
        sys.exit("another copy of ZenWatt was started")
    from PySide6.QtWidgets import QApplication

    app = QApplication(["zenwatt"])
    from corecycler.config.settings import load_settings
    from corecycler.gui import style
    from corecycler.gui.main_window import MainWindow

    app.setStyle("Fusion")
    style.follow(app, load_settings().theme)
    window = MainWindow()
    if window._tabs.count() < 1:
        sys.exit("the window is empty")
    window.shut_down()


if __name__ == "__main__":
    main(*sys.argv[1:])
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)  # built and ended; how Python takes the window apart says nothing

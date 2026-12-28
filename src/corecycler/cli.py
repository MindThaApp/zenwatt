"""Headless commands — tune, resume and inspect sessions without a display."""

from __future__ import annotations

import contextlib
import os
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.config import tools
from corecycler.config.settings import load_settings

if TYPE_CHECKING:
    from collections.abc import Callable

    from corecycler.config.tools import Resolution

EXIT_COMPLETED = 0
EXIT_PAUSED = 3
EXIT_QUARANTINED = 4
EXIT_REFUSED = 5
EXIT_ENGINE_ABORTED = 6
EXIT_LOCKED = 7
EXIT_SIGNAL = 130
SIGNAL_POLL_MS = 200  # how soon a run notices a stop signal

USAGE = """\
corecycler headless commands:

  corecycler doctor               report every external tool and where it resolved
  corecycler access [setup|remove|launcher APP_DIR PYTHON]
                                  hardware access without sudo: show what works, run the
                                  one-time setup or remove it (admin password via pkexec),
                                  or print a no-sudo launcher script
  corecycler status               list tuner sessions and their state
  corecycler tune [--config F]    start a NEW tuning session and run to the end
  corecycler resume [SESSION_ID]  resume a mid-run/paused session (newest if omitted)
  corecycler service               background service: continue the newest unfinished
                                  session after a crash or reboot (or the session the
                                  app asked for); used by corecycler-tuner.service
  corecycler retest [--config F] [--dry-run-plan]
                                  compare the last tested setup with now and re-test
                                  only what changed (--dry-run-plan: print the plan only;
                                  without --config the tested setup's settings are used)
  corecycler profile list         list workload profiles and whether each is proven
  corecycler profile apply NAME [--allow-unproven]
                                  apply a stored workload profile (needs a clean tuner state)
  corecycler panic                stop tuning and set every undervolt and clock cap to stock
                                  (saves a record of what was live first)
  corecycler panic --install-sudoers | --remove-sudoers
                                  allow (or stop allowing) only the panic command to run
                                  through sudo without a password, for a keyboard shortcut
  corecycler restore-good [--yes] apply only proven values from the last panic record or
                                  the newest session/tested setup, and the proven iGPU value
                                  (asks first without --yes)
  corecycler igpu-tune [--start N] [--step N] [--floor N] [--soak-min N] [--confirm-min N]
                       [--temp-limit C] [--load auto|vkmark|glmark2|llama-bench]
                                  search the iGPU Curve Optimizer under GPU load (the value is
                                  applied only while a test runs; floor -15 at most)
  corecycler igpu-tune --resume [--resume-from N]
                                  continue the unfinished iGPU session (a failed value counts
                                  as failed and the search backs off from it)
  corecycler co-check [--core N] [--offset -N] [--seconds N] [--rounds N] [--all-core]
                                  check that a Curve Optimizer write changes power or clock

tune/resume/retest/service options:
  --trust-co-writes               trust SMU-accepted CO writes on CPUs whose CO
                                  read-back is unsupported (values are assumed,
                                  not verified); env CORECYCLER_TRUST_CO_WRITES=1
  --co-reapply-minutes N          in trust mode, re-send the written CO values
                                  every N minutes (0 = off)

Exit codes: 0 completed, 3 paused (needs attention), 4 quarantined,
5 refused (bad config/environment), 6 engine aborted, 7 already running,
130 stopped by signal (offsets reverted to baseline).

Running the binary with no command opens the GUI.
"""


def cli_main(argv: list[str]) -> int:
    command = argv[0]
    if command == "doctor":
        return cmd_doctor()
    if command == "status":
        return cmd_status()
    if command == "profile":
        return _cmd_profile(argv[1:])
    if command == "access":
        return cmd_access(argv[1:])
    if command == "panic":
        return cmd_panic(argv[1:])
    if command == "restore-good":
        return cmd_restore_good(argv[1:])
    if command == "igpu-tune":
        return cmd_igpu_tune(argv[1:])
    if command == "co-check":
        from corecycler.power.co_effect import cli_main as co_check_main

        return co_check_main(argv[1:])
    if command in ("tune", "resume", "retest", "service"):
        parsed = _trust_options(argv[1:])
        if parsed is _INVALID:
            print(f"corecycler {command}: --co-reapply-minutes requires a whole number >= 0", file=sys.stderr)
            return EXIT_REFUSED
        trust, minutes, args = parsed
        trust_kw = {"trust_co_writes": trust, "co_reapply_minutes": minutes}
    if command == "service":
        return cmd_service(**trust_kw)
    if command == "tune":
        config_path = _flag_value(args, "--config")
        if config_path is _INVALID:
            print("corecycler tune: --config requires a file path", file=sys.stderr)
            return EXIT_REFUSED
        return cmd_run(config_path=config_path, resume_id=None, auto_resume=False, **trust_kw)
    if command == "retest":
        config_path = _flag_value(args, "--config")
        if config_path is _INVALID:
            print("corecycler retest: --config requires a file path", file=sys.stderr)
            return EXIT_REFUSED
        return cmd_retest(config_path=config_path, dry_run="--dry-run-plan" in args, **trust_kw)
    if command == "resume":
        rest = [a for a in args if not a.startswith("-")]
        if len(rest) > 1:
            print("corecycler resume: at most one SESSION_ID", file=sys.stderr)
            return EXIT_REFUSED
        if rest:
            try:
                session_id = int(rest[0])
            except ValueError:
                print(f"corecycler resume: invalid session id {rest[0]!r}", file=sys.stderr)
                return EXIT_REFUSED
            return cmd_run(config_path=None, resume_id=session_id, auto_resume=False, **trust_kw)
        return cmd_run(config_path=None, resume_id=None, auto_resume=True, **trust_kw)
    print(USAGE, file=sys.stderr)
    return EXIT_REFUSED


_INVALID = object()


def cmd_access(args: list[str]) -> int:
    from corecycler import access
    from corecycler.access import leftovers, setup

    if not args:
        st = access.detect()
        print(st.summary)
        for line in st.capability_lines():
            print("  " + line)
        return 0
    if args == ["setup"] or args == ["remove"]:
        if args[0] == "setup":
            st = access.detect()
            if st.installed_newer:
                print(
                    f"The installed helper is version {st.installed_version}, newer than this ZenWatt's. "
                    'Update ZenWatt, or run "access remove" first and then "access setup".',
                    file=sys.stderr,
                )
                return EXIT_REFUSED
            path, sha = setup.source_description()
            print(f"Installing {path}\nChecksum (SHA-256): {sha}")
            if not access.source_protected():
                print(setup.UNPROTECTED_NOTE)
            ok, msg = setup.run_setup(expected_sha=sha)
        else:
            ok, msg = setup.run_uninstall()
            if ok:
                msg = "\n".join([msg, *leftovers.lines()])
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else EXIT_REFUSED
    if args[:1] == ["launcher"] and len(args) == 3:
        print(setup.launcher_script(args[1], args[2]), end="")
        return 0
    print("usage: corecycler access [setup | remove | launcher APP_DIR PYTHON]", file=sys.stderr)
    return EXIT_REFUSED


def _cmd_profile(args: list[str]) -> int:
    from corecycler.profiles import workload

    if args == ["list"]:
        return workload.cli_list()
    if args[:1] == ["apply"]:
        names = [a for a in args[1:] if not a.startswith("--")]
        flags = [a for a in args[1:] if a.startswith("--")]
        if len(names) == 1 and set(flags) <= {"--allow-unproven"}:
            return workload.cli_apply(names[0], allow_unproven="--allow-unproven" in flags)
    print("usage: corecycler profile list | profile apply NAME [--allow-unproven]", file=sys.stderr)
    return EXIT_REFUSED


def doctor_lines(resolutions: list[Resolution], unmet: list[str]) -> list[str]:
    """The dependency report, one tool per line, grouped by how much it matters."""
    width = max(len(r.key) for r in resolutions)
    lines = ["corecycler doctor", ""]
    for kind in (tools.BACKEND, tools.CORE, tools.OPTIONAL):
        lines.append(kind)
        for resolution in [r for r in resolutions if tools.TOOLS[r.key].kind == kind]:
            detail = str(resolution.path) if resolution.path else resolution.problem
            lines.append(f"  {resolution.key:<{width}}  {resolution.origin:<7} {detail}")
            if resolution.path is None:
                lines += [f"    candidate: {c}" for c in tools.discover(resolution.key)]
        lines.append("")
    if os.geteuid() == 0:
        lines += [tools.SUDO_PATH_NOTE, ""]
    lines.append("Pin a path with CORECYCLER_<TOOL>_BIN, or in the GUI when a backend is missing.")
    lines.append("")
    lines += [f"doctor: FAILED -- {problem}" for problem in unmet] or ["doctor: ok"]
    return lines


def cmd_doctor() -> int:
    tools.load_configured_paths()
    resolutions = tools.report()
    unmet = tools.unmet_requirements(resolutions)
    for line in doctor_lines(resolutions, unmet):
        print(line)
    for line in igpu_doctor_lines():
        print(line)
    return EXIT_REFUSED if unmet else EXIT_COMPLETED


def igpu_doctor_lines(which=None, source=None) -> list[str]:
    """Optional: GPU load tools and the kernel-log source iGPU tuning needs."""
    import shutil

    from corecycler.engine import gpu_monitor
    from corecycler.engine.backends import gpu_load

    return ["", *gpu_load.doctor_lines(which or shutil.which), *gpu_monitor.doctor_lines(source)]


def _panic_hardware():
    """(smu or None, db or None) for panic/restore; each part optional."""
    from corecycler.config.settings import trust_co_writes_enabled
    from corecycler.engine.topology import detect_topology
    from corecycler.history.db import DEFAULT_DB_PATH, HistoryDB

    smu = None
    try:
        topology = detect_topology()
        if topology is not None and topology.cores:
            smu = _build_smu(topology, trust_writes=trust_co_writes_enabled(load_settings()))
    except Exception as e:
        print(f"corecycler: SMU driver unavailable: {e}", file=sys.stderr)
    db = None
    try:
        if Path(DEFAULT_DB_PATH).is_file():
            db = HistoryDB()
    except Exception as e:
        print(f"corecycler: history database unavailable: {e}", file=sys.stderr)
    return smu, db


def cmd_panic(args: list[str], *, hardware=None, installer=None) -> int:
    from corecycler import panic, panic_shortcut

    if args in (["--install-sudoers"], ["--remove-sudoers"]):
        inst = installer or panic_shortcut.PanicSudoers()
        if args == ["--remove-sudoers"]:
            ok, msg = inst.remove()
            print(msg)
            return EXIT_COMPLETED if ok else EXIT_REFUSED
        user = panic_shortcut.invoking_user()
        ok, msg = inst.install(user)
        print(msg)
        if not ok:
            return EXIT_REFUSED
        print(panic_shortcut.shortcut_help())
        return EXIT_COMPLETED
    if args:
        print("usage: corecycler panic [--install-sudoers | --remove-sudoers]", file=sys.stderr)
        return EXIT_REFUSED
    if warning := panic_shortcut.unsafe_rule(installer or panic_shortcut.PanicSudoers()):
        print(warning, file=sys.stderr)
    smu, db = hardware if hardware is not None else _panic_hardware()
    try:
        report = panic.panic(smu=smu, db=db)
    finally:
        if db is not None and hardware is None:
            db.close()
    for line in report.lines():
        print(line, flush=True)
    return EXIT_COMPLETED if report.ok else 1


def cmd_restore_good(args: list[str], *, hardware=None, ask=input) -> int:
    from corecycler import panic

    if set(args) - {"--yes"}:
        print("usage: corecycler restore-good [--yes]", file=sys.stderr)
        return EXIT_REFUSED
    smu, db = hardware if hardware is not None else _panic_hardware()
    try:
        plan = panic.plan_restore(db)
        for line in plan.lines():
            print(line)
        if not plan.offsets and plan.igpu_clock_mhz is None and not plan.limits and plan.igpu_co is None:
            print("Nothing to restore.")
            return EXIT_COMPLETED
        if "--yes" not in args:
            try:
                answer = ask("Apply these values? [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                print("Nothing changed.")
                return EXIT_COMPLETED
        report = panic.restore_good(plan, smu=smu)
    finally:
        if db is not None and hardware is None:
            db.close()
    for line in report.lines():
        print(line, flush=True)
    return EXIT_COMPLETED if report.ok else 1


def _trust_options(args: list[str]):
    """Strip the trust-mode flags: (trust or None, minutes or None, other args)."""
    trust = True if "--trust-co-writes" in args else None
    rest = [a for a in args if a != "--trust-co-writes"]
    raw = _flag_value(rest, "--co-reapply-minutes")
    if raw is None:
        return trust, None, rest
    if raw is _INVALID or not raw.isdigit():
        return _INVALID
    i = rest.index("--co-reapply-minutes")
    return trust, int(raw), rest[:i] + rest[i + 2 :]


def _flag_value(args: list[str], flag: str):
    if flag not in args:
        return None
    i = args.index(flag)
    if i + 1 >= len(args):
        return _INVALID
    return args[i + 1]


def cmd_status(db=None) -> int:
    from corecycler.history.db import HistoryDB
    from corecycler.tuner import persistence as tp

    own_db = db is None
    if db is None:
        db = HistoryDB()
    try:
        sessions = db.list_tuner_sessions(limit=50)
        if not sessions:
            print("no tuner sessions")
            return EXIT_COMPLETED
        for sess in sessions:
            states = tp.load_core_states(db, sess.id)
            done = sum(1 for cs in states.values() if cs.phase in ("confirmed", "hardened"))
            print(
                f"#{sess.id}  {sess.status:<12} {done}/{len(states)} cores done  "
                f"created {sess.created_at[:19]}  {sess.cpu_model or ''}"
            )
        return EXIT_COMPLETED
    finally:
        if own_db:
            db.close()


def format_plan(plan, snapshot_row: dict | None = None) -> list[str]:
    """Human-readable re-test plan."""
    from corecycler.tuner.estimate import format_duration

    lines = []
    if snapshot_row is not None:
        lines.append(f"Tested setup: session #{snapshot_row['session_id']}, saved {snapshot_row['created_at'][:19]}")
    if plan.changes:
        lines.append("Changes since the tested setup:")
        lines += [f"  - {c}" for c in plan.changes]
    for w in plan.warnings:
        lines.append(f"WARNING: {w}")
    if plan.nothing_to_test:
        lines.append("Everything already tested: nothing to re-test.")
        return lines
    lines.append(f"Planned tests (about {format_duration(plan.seconds())} in total):")
    lines += [f"  [{i.key}] {i.label} (~{format_duration(i.seconds)})" for i in plan.items]
    return lines


def cmd_retest(
    config_path: str | None,
    dry_run: bool,
    *,
    db=None,
    current_factory=None,
    engine_factory=None,
    trust_co_writes: bool | None = None,
    co_reapply_minutes: int | None = None,
) -> int:
    """Plan a re-test from the newest tested-setup snapshot and run it."""
    from corecycler.history.db import HistoryDB
    from corecycler.tuner import persistence as tp
    from corecycler.tuner import retest as rt
    from corecycler.tuner.config import TunerConfig

    own_db = db is None
    if db is None:
        db = HistoryDB()
    try:
        row = tp.get_latest_snapshot(db)
        snapshot = rt.load_snapshot(row["snapshot_json"]) if row else None
        if snapshot is None:
            print("corecycler retest: no tested setup yet -- finish a full tune first", file=sys.stderr)
            return EXIT_REFUSED
        if config_path is not None:
            try:
                config = TunerConfig.from_json(Path(config_path).read_text())
            except OSError as e:
                print(f"corecycler: cannot read config: {e}", file=sys.stderr)
                return EXIT_REFUSED
        else:
            session = tp.get_session(db, row["session_id"])
            config = TunerConfig.from_json(session.config_json if session else "{}")
        errors = config.validate()
        if errors:
            print("corecycler: invalid config: " + "; ".join(errors), file=sys.stderr)
            return EXIT_REFUSED
        current = (current_factory or _current_setup)(config, rt.proven_offsets(snapshot), trust_co_writes)
        if current is None:
            return EXIT_REFUSED
        plan = rt.plan_retest(snapshot, current)
        for line in format_plan(plan, row):
            print(line, flush=True)
        if dry_run or plan.nothing_to_test:
            return EXIT_COMPLETED
        spec = rt.build_spec(plan, snapshot, [i.key for i in plan.items])
        return cmd_run(
            config_path=None,
            resume_id=None,
            auto_resume=False,
            engine_factory=engine_factory,
            db=db,
            trust_co_writes=trust_co_writes,
            co_reapply_minutes=co_reapply_minutes,
            config=config,
            retest_spec=spec,
        )
    finally:
        if own_db:
            db.close()


def _current_setup(config, cores, trust_co_writes: bool | None):
    """The current setup (read-only): CO values applied now, limits, versions, recipe."""
    from corecycler.config.settings import trust_co_writes_enabled
    from corecycler.engine.backends import get_backend, load_all
    from corecycler.engine.topology import detect_topology
    from corecycler.tuner import retest as rt

    load_all()
    tools.load_configured_paths()
    topology = detect_topology()
    if topology is None or not topology.cores:
        print("corecycler: CPU topology detection failed", file=sys.stderr)
        return None
    smu = _build_smu(topology, trust_writes=trust_co_writes_enabled(load_settings(), trust_co_writes))

    def available(tool: str) -> bool:
        try:
            return get_backend(tool).is_available()
        except KeyError:
            return False

    return rt.current_state(config, smu, sorted(cores), topology.model_name, available=available)


def _build_smu(topology, trust_writes: bool = False):
    from corecycler.smu.commands import detect_generation, get_commands
    from corecycler.smu.driver import RyzenSMU, core_map_blocked

    commands = get_commands(detect_generation(topology.family, topology.model, topology.model_name))
    if commands is None or not commands.has_co or not RyzenSMU.is_available():
        return None
    smu = RyzenSMU(commands, trust_writes=trust_writes)
    smu.set_topology(topology)
    map_err = core_map_blocked(smu)
    if map_err is not None:
        print(f"corecycler: per-core CO disabled: {map_err}", file=sys.stderr)
        return None
    return smu


def cmd_run(
    config_path: str | None,
    resume_id: int | None,
    auto_resume: bool,
    *,
    engine_factory=None,
    db=None,
    trust_co_writes: bool | None = None,
    co_reapply_minutes: int | None = None,
    config=None,
    retest_spec: dict | None = None,
    app_lock: bool = True,
    tuner_lock=None,
    pause_requested: Callable[[], bool] | None = None,
    limits_approved: bool = False,
) -> int:
    """Run one session to its end. The background service passes its already
    held ``tuner_lock``, skips the app lock (the window may stay open as a
    viewer) and polls ``pause_requested`` once a second."""
    from PySide6.QtCore import QCoreApplication, QTimer

    from corecycler import service as svc

    app = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])

    instance_lock = None
    if app_lock:
        instance_lock = svc.acquire_app_lock()
        if instance_lock is None:
            print("corecycler: another instance is already running.", file=sys.stderr)
            return EXIT_LOCKED
    if tuner_lock is None:
        tuner_lock = svc.acquire_tuner_lock(svc.START_LOCK_WAIT_MS)
        if tuner_lock is None:
            print(
                "corecycler: a tuner is already running (the background service or another instance).",
                file=sys.stderr,
            )
            return EXIT_LOCKED

    from corecycler.engine import containment, freq_cap

    stale_cap = freq_cap.restore_stale()
    if stale_cap:
        print(f"corecycler: {stale_cap}", file=sys.stderr)
    leftover = containment.stop_leftover_scopes()
    if leftover:
        print(f"corecycler: {leftover}", file=sys.stderr)

    from corecycler.engine.backends import get_backend, load_all
    from corecycler.engine.topology import detect_topology
    from corecycler.history.db import HistoryDB
    from corecycler.tuner import persistence as tp
    from corecycler.tuner.config import TunerConfig
    from corecycler.tuner.engine import TunerEngine

    if config is None:
        config = TunerConfig()
    if config_path is not None:
        try:
            config = TunerConfig.from_json(Path(config_path).read_text())
        except OSError as e:
            print(f"corecycler: cannot read config: {e}", file=sys.stderr)
            return EXIT_REFUSED
    errors = config.validate()
    if errors:
        print("corecycler: invalid config: " + "; ".join(errors), file=sys.stderr)
        return EXIT_REFUSED

    load_all()
    tools.load_configured_paths()
    if db is None:
        db = HistoryDB()
    smu = None
    reapply_minutes = 0
    trust = False
    if engine_factory is not None:
        engine = engine_factory(db, config)
    else:
        from corecycler.config.settings import trust_co_writes_enabled

        settings = load_settings()
        trust = trust_co_writes_enabled(settings, trust_co_writes)
        reapply_minutes = settings.co_reapply_minutes if co_reapply_minutes is None else co_reapply_minutes
        topology = detect_topology()
        if topology is None or not topology.cores:
            print("corecycler: CPU topology detection failed", file=sys.stderr)
            return EXIT_REFUSED
        smu = _build_smu(topology, trust_writes=trust)
        if smu is None:
            print(
                "corecycler: per-core SMU access is unavailable — the tuner "
                "needs it (any refusal reason is printed above; otherwise "
                "check modprobe ryzen_smu and device permissions).",
                file=sys.stderr,
            )
            return EXIT_REFUSED
        try:
            backend = get_backend(config.backend)
        except KeyError:
            print(f"corecycler: unknown backend {config.backend!r}", file=sys.stderr)
            return EXIT_REFUSED
        if not backend.is_available():
            resolution = backend.resolution()
            print(
                f"corecycler: backend {config.backend!r} {resolution.problem} -- "
                f"install {tools.TOOLS[config.backend].package}, or set "
                f"{tools.env_var(config.backend)}; run 'corecycler doctor' for the full report",
                file=sys.stderr,
            )
            return EXIT_REFUSED
        engine = TunerEngine(db=db, topology=topology, smu=smu, backend=backend, config=config)
        if trust:
            print(
                "corecycler: trust-CO-writes mode ON — CO values are assumed applied, "
                "NOT verified (read-back unsupported on this CPU)",
                flush=True,
            )

    outcome: dict[str, int] = {}

    def finish(code: int, *, force: bool = False) -> None:
        if force:
            outcome["exit"] = code
        else:
            outcome.setdefault("exit", code)
        app.quit()

    engine.log_message.connect(_say)
    engine.session_completed.connect(lambda _p: finish(EXIT_COMPLETED, force=True))

    def finish_after_test(code: int) -> None:
        # A pause takes effect after the test in flight: exiting under a live
        # worker would kill the stress run mid-verdict.
        if getattr(engine, "test_in_flight", False):
            QTimer.singleShot(500, lambda: finish_after_test(code))
            return
        finish(code)

    def on_status(status: str) -> None:
        if status == "paused":
            finish_after_test(EXIT_PAUSED)
        elif status == "quarantined":
            finish(EXIT_QUARANTINED)
        elif status == "idle":
            finish(EXIT_ENGINE_ABORTED)

    engine.status_changed.connect(on_status)

    asked: list[int] = []

    def stop_when_asked() -> bool:
        """Stops the run after a signal. Called between steps, never from inside one."""
        if not asked:
            return False
        if "exit" not in outcome or outcome["exit"] != EXIT_SIGNAL:
            outcome["exit"] = EXIT_SIGNAL
            _say(f"corecycler: signal {asked[0]} — aborting (offsets revert)")
            try:
                engine.abort()
            finally:
                app.quit()
        return True

    # The handler only takes note: it can come in the middle of a write to the processor or to the history.
    previous_handlers = {
        sig: signal.signal(sig, lambda signum, _frame: asked.append(signum)) for sig in (signal.SIGINT, signal.SIGTERM)
    }

    def restore_handlers() -> None:
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)

    signal_watch = QTimer()
    signal_watch.setInterval(SIGNAL_POLL_MS)
    signal_watch.timeout.connect(stop_when_asked)

    def on_uncaught(exc_type, exc, tb) -> None:
        # Qt only prints an error raised in a slot and carries on: a full disk
        # would leave every offset applied with nothing running.
        with contextlib.suppress(OSError, ValueError):
            previous_hook(exc_type, exc, tb)
        _say(f"corecycler: internal error ({exc}) -- aborting (offsets revert)", error=True)
        try:
            engine.abort()
        finally:
            finish(EXIT_ENGINE_ABORTED, force=True)

    # A run never tests under per-core clock limits: lift them (recorded) and
    # put them back once the engine has removed its test caps and reset its CO.
    from corecycler.power import core_limits

    lifted_ok, note = core_limits.suspend_for_run()
    if not lifted_ok:
        print(f"corecycler: {note}", file=sys.stderr)
        restore_handlers()
        return EXIT_REFUSED
    if note:
        print(f"corecycler: {note}", flush=True)
    previous_hook, sys.excepthook = sys.excepthook, on_uncaught
    try:
        if resume_id is not None or auto_resume:
            # A resumed session keeps its saved config, but the stop temperature
            # is an app setting: use the current one.
            engine.stop_temperature_c = load_settings().tuner_stop_temp_c
            engine.limits_approved = limits_approved
        if auto_resume and resume_id is None:
            session = tp.pick_auto_resume_session(db)
            if session is None:
                sessions = db.list_resumable_tuner_sessions()
                if not sessions:
                    print("corecycler: no resumable session", file=sys.stderr)
                    return EXIT_REFUSED
                session = sessions[0]
            resume_id = session.id
        try:
            if resume_id is not None:
                engine.resume(resume_id)
            elif retest_spec is not None:
                engine.start_retest(retest_spec)
            else:
                engine.start()
        except BaseException:
            engine.abort()  # it may have set the first values already
            raise

        if stop_when_asked() or "exit" in outcome:
            return outcome["exit"]
        if engine.status not in ("running", "validating", "hunting"):
            print(
                f"corecycler: engine did not start (status {engine.status}) — see log",
                file=sys.stderr,
            )
            return EXIT_REFUSED

        from corecycler.smu.reapply import start_reapplier

        poller = None
        if pause_requested is not None:

            def poll_pause() -> None:
                if pause_requested() and engine.status in ("running", "validating", "hunting"):
                    _say("corecycler: pause requested -- pausing after the current test")
                    engine.pause()

            poller = QTimer()
            poller.setInterval(1000)
            poller.timeout.connect(poll_pause)
            poller.start()

        reapplier = start_reapplier(smu, trust, reapply_minutes)
        signal_watch.start()
        try:
            app.exec()
            if engine.status in ("running", "validating", "hunting"):
                stop_when_asked()  # it came as the loop ended
        finally:
            signal_watch.stop()
            if poller is not None:
                poller.stop()
            if reapplier is not None:
                reapplier.stop()
        code = outcome.get("exit", EXIT_ENGINE_ABORTED)
        _notify_outcome(code)
        return code
    finally:
        sys.excepthook = previous_hook
        back_ok, back = core_limits.put_back()
        if back:
            _say(f"corecycler: {back}", error=not back_ok)
        restore_handlers()


def _say(text: str, error: bool = False) -> None:
    """A line for the terminal. One that is gone (``| tee`` ended) must not end or upset the run."""
    with contextlib.suppress(OSError, ValueError):
        print(text, file=sys.stderr if error else sys.stdout, flush=True)


# --- iGPU tuning --------------------------------------------------------------------

_IGPU_INT_FLAGS = {"--start": "start", "--step": "step", "--floor": "floor"}
_IGPU_NUM_FLAGS = {"--soak-min": "soak_min", "--confirm-min": "confirm_min", "--temp-limit": "temp_limit_c"}
IGPU_USAGE = (
    "usage: corecycler igpu-tune [--start N] [--step N] [--floor N] [--soak-min N] [--confirm-min N] "
    "[--temp-limit C] [--load NAME] | igpu-tune --resume [--resume-from N]"
)


def parse_igpu_args(args: list[str]) -> dict | str:
    """{"config": {...}, "resume": bool, "resume_from": int | None}, or an error."""
    out: dict = {"config": {}, "resume": False, "resume_from": None}
    i = 0
    while i < len(args):
        flag = args[i]
        if flag == "--resume":
            out["resume"] = True
            i += 1
            continue
        if flag not in (*_IGPU_INT_FLAGS, *_IGPU_NUM_FLAGS, "--load", "--resume-from"):
            return f"unknown option {flag!r}"
        if i + 1 >= len(args):
            return f"{flag} needs a value"
        raw = args[i + 1]
        i += 2
        if flag == "--load":
            out["config"]["load"] = raw
            continue
        try:
            value = int(raw) if flag in _IGPU_INT_FLAGS or flag == "--resume-from" else float(raw)
        except ValueError:
            return f"{flag} needs a number, not {raw!r}"
        if flag == "--resume-from":
            out["resume_from"] = value
        else:
            out["config"][(_IGPU_INT_FLAGS | _IGPU_NUM_FLAGS)[flag]] = value
    if out["resume"] and out["config"]:
        return "--resume continues the session with its own settings; give no other settings"
    if out["resume_from"] is not None and not out["resume"]:
        return "--resume-from needs --resume"
    return out


def cmd_igpu_tune(args: list[str], *, runner=None) -> int:
    from corecycler import service as svc
    from corecycler.tuner.igpu_tuner import IgpuTuneConfig

    parsed = parse_igpu_args(args)
    if isinstance(parsed, str):
        print(f"corecycler igpu-tune: {parsed}\n{IGPU_USAGE}", file=sys.stderr)
        return EXIT_REFUSED
    config = IgpuTuneConfig(**parsed["config"])
    errors = [] if parsed["resume"] else config.validate()
    if errors:
        print("corecycler igpu-tune: " + "; ".join(errors), file=sys.stderr)
        return EXIT_REFUSED
    lock = svc.acquire_tuner_lock(svc.START_LOCK_WAIT_MS)
    if lock is None:
        print("corecycler: a tuner is already running (CPU or iGPU) -- not starting another", file=sys.stderr)
        return EXIT_LOCKED
    try:
        return (runner or run_igpu)(config=config, resume=parsed["resume"], resume_from=parsed["resume_from"])
    finally:
        lock.unlock()


_IGPU_EXIT = {"completed": EXIT_COMPLETED, "paused": EXIT_PAUSED, "stopped": EXIT_PAUSED, "failed": EXIT_ENGINE_ABORTED}


def run_igpu(
    *,
    config=None,
    resume: bool = False,
    resume_from: int | None = None,
    pause_requested: Callable[[], bool] | None = None,
    zen=None,
    factories=None,
    preflight=None,
    tuner_kw: dict | None = None,
) -> int:
    """Run (or resume) the iGPU session in this process. The caller holds the tuner lock."""
    from corecycler.power import zensmu as zs
    from corecycler.tuner import igpu_guard
    from corecycler.tuner import igpu_tuner as igt

    zen = zen or zs.ZenSmu()
    state = None
    if resume:
        state = igt.load_state()
        if state is None:
            print("corecycler igpu-tune: no iGPU session to resume", file=sys.stderr)
            return EXIT_REFUSED
        if resume_from is not None:
            try:
                line = igt.edit_resume(state, resume_from)
            except ValueError as e:
                print(f"corecycler igpu-tune: {e}", file=sys.stderr)
                return EXIT_REFUSED
            if line:
                print(line, flush=True)
                igt.save_state(state)
        if state.status not in igt.RESUMABLE:
            print(f"corecycler igpu-tune: the iGPU session is {state.status}; nothing to resume", file=sys.stderr)
            return EXIT_REFUSED
        if line := igt.load_without_window(state):
            print(line, flush=True)
        config = state.config
    problems = (preflight or igt.preflight)(config, zen=zen)
    if problems:
        for p in problems:
            print(f"corecycler igpu-tune: {p}", file=sys.stderr)
        return EXIT_REFUSED
    if state is None:
        state = igt.new_session(config)
    for line in igt.describe(state):
        print(line, flush=True)
    if igt.draws_desktop():
        print(f"Warning: {igt.DESKTOP_WARNING}", flush=True)
    load_factory, monitor_factory = factories or igt.default_factories(config)
    tuner = igt.IgpuTuner(
        state,
        zen=zen,
        load_factory=load_factory,
        monitor_factory=monitor_factory,
        on_log=_say,
        pause_requested=pause_requested,
        **{"guard": igpu_guard.start, **(tuner_kw or {})},
    )
    stopped: dict[str, int] = {}

    def on_signal(signum, _frame) -> None:
        stopped["signal"] = signum
        tuner.request_stop()
        # Not print(): the signal can come while a line is being printed, and that is an error.
        with contextlib.suppress(OSError):
            os.write(1, f"corecycler: signal {signum} -- stopping; the iGPU goes back to 0\n".encode())

    previous = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        status = tuner.run()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    code = EXIT_SIGNAL if stopped else _IGPU_EXIT.get(status, EXIT_ENGINE_ABORTED)
    _notify_outcome(code)
    return code


def _service_igpu(request: dict | None, settings, sleep, uptime, runner) -> int:
    """The background service's iGPU branch: start, or resume (automatically
    after a crash, counted against the per-session limit, after the settle wait)."""
    from corecycler import service as svc
    from corecycler.tuner import igpu_tuner as igt

    runner = runner or run_igpu
    svc.take_pause_request()  # a pause aimed at an earlier run
    if request is not None and request["action"] == svc.IGPU_START:
        try:
            config = igt.IgpuTuneConfig.from_json(request["config"])
        except (ValueError, TypeError) as e:
            print(f"corecycler service: unusable iGPU tuning settings: {e}", file=sys.stderr)
            return EXIT_REFUSED
        print("corecycler service: starting an iGPU tuning session for the app", flush=True)
        return runner(config=config, pause_requested=svc.take_pause_request)
    state = igt.load_state()
    if state is None or state.status not in igt.RESUMABLE:
        print("corecycler service: no unfinished iGPU session", flush=True)
        return EXIT_COMPLETED
    if request is None:
        limit = max(1, settings.service_max_auto_resumes)
        if state.resumes >= limit:
            state.status = igt.PAUSED
            state.note = (
                f"Stopped continuing automatically after {state.resumes} automatic resumes. Check, then Resume."
            )
            igt.save_state(state)
            print(f"corecycler service: iGPU session not resumed -- {state.note}", flush=True)
            return EXIT_PAUSED
        state.resumes += 1
        igt.save_state(state)
        print(f"corecycler service: automatic iGPU resume {state.resumes} of {limit}", flush=True)
        wait = max(0.0, settings.service_settle_seconds - uptime())
        if wait > 0:
            print(f"corecycler service: waiting {wait:.0f} s for the desktop to settle", flush=True)
            if not _settle(wait, sleep, svc.take_pause_request):
                state.status, state.note = igt.PAUSED, "Paused from the app before the automatic resume started."
                igt.save_state(state)
                return EXIT_PAUSED
    else:
        state.resumes = 0
        igt.save_state(state)
    print("corecycler service: resuming the iGPU session", flush=True)
    return runner(resume=True, pause_requested=svc.take_pause_request)


def _service_hold(db, session_id: int, reason: str, *, pause: bool = False) -> None:
    """Stop continuing a session automatically, with a reason the app shows.

    Quiet on purpose (see HistoryDB.set_service_state): the next resume must
    still see the reboot. The status stays as the crash left it, so a later
    Resume attributes the crash exactly as it would have; only a pause the
    user asked for marks it paused.
    """
    from corecycler.tuner import persistence as tp
    from corecycler.tuner.engine import _read_boot_id

    session = tp.get_session(db, session_id)
    if session is not None and session.service_note != reason:
        tp.log_event(db, session_id, f"Background service: {reason}", _read_boot_id(), severity="warning")
    tp.set_service_state(db, session_id, note=reason, status="paused" if pause else None)
    print(f"corecycler service: session #{session_id} not resumed -- {reason}", flush=True)


def _settle(seconds: float, sleep: Callable[[float], None], pause_requested: Callable[[], bool]) -> bool:
    """Wait for the desktop to settle; False when a pause was asked for meanwhile."""
    left = seconds
    while left > 0:
        if pause_requested():
            return False
        step = min(1.0, left)
        sleep(step)
        left -= step
    return not pause_requested()


def cmd_service(
    *,
    db=None,
    engine_factory=None,
    zen=None,
    read_limits=None,
    sleep: Callable[[float], None] | None = None,
    uptime: Callable[[], float] | None = None,
    run=None,
    igpu_run=None,
    lock_wait_ms: int = 10_000,
    trust_co_writes: bool | None = None,
    co_reapply_minutes: int | None = None,
) -> int:
    """The background service: continue tuning after a crash or reboot.

    Runs the session the app asked for (start/resume request), else the newest
    mid-run session, headless until it finishes, pauses or quarantines. Before
    an automatic resume it counts against the per-session limit and waits for
    the desktop to settle; after a reboot it puts the session's Fmax and power
    limits back first, and pauses instead of tuning under different ones or
    raising a limit the session only recorded.
    """
    import time

    from PySide6.QtCore import QCoreApplication

    from corecycler import service as svc
    from corecycler.engine import containment, freq_cap
    from corecycler.history.db import HistoryDB
    from corecycler.tuner import persistence as tp
    from corecycler.tuner.config import TunerConfig
    from corecycler.tuner.engine import _read_boot_id, _rebooted_since

    sleep = sleep or time.sleep
    uptime = uptime or svc.uptime_seconds
    run = run or cmd_run
    QCoreApplication.instance() or QCoreApplication(sys.argv[:1])

    lock = svc.acquire_tuner_lock(wait_ms=lock_wait_ms)
    if lock is None:
        print("corecycler service: a tuner is already running -- not starting a second one", file=sys.stderr)
        return EXIT_LOCKED
    own_db = db is None
    try:
        settings = load_settings()
        request = svc.take_request()
        if not settings.auto_resume_service:
            print("corecycler service: continuing after a crash is turned off -- nothing to do", flush=True)
            return EXIT_COMPLETED
        stale_cap = freq_cap.restore_stale()
        if stale_cap:
            print(f"corecycler service: {stale_cap}", flush=True)
        leftover = containment.stop_leftover_scopes()
        if leftover:
            print(f"corecycler service: {leftover}", flush=True)
        if request is not None and request["action"] in (svc.IGPU_START, svc.IGPU_RESUME):
            return _service_igpu(request, settings, sleep, uptime, igpu_run)
        if db is None:
            db = HistoryDB()
        if request is None:
            from corecycler.tuner import igpu_tuner as igt

            igpu_state = igt.load_state()
            if igpu_state is not None and igpu_state.status == igt.RUNNING:
                cpu = tp.pick_auto_resume_session(db)
                if cpu is None or igt.newer_than(igpu_state, db.latest_session_activity(cpu.id)):
                    return _service_igpu(None, settings, sleep, uptime, igpu_run)
        common = {
            "engine_factory": engine_factory,
            "db": db,
            "trust_co_writes": trust_co_writes,
            "co_reapply_minutes": co_reapply_minutes,
            "app_lock": False,
            "tuner_lock": lock,
            "pause_requested": svc.take_pause_request,
        }
        if request is not None and request["action"] == "start":
            svc.take_pause_request()  # a pause aimed at an earlier run
            print("corecycler service: starting a new session for the app", flush=True)
            spec = request.get("retest_spec")
            return run(
                None,
                None,
                False,
                config=TunerConfig.from_json(request["config"]),
                retest_spec=spec if isinstance(spec, dict) else None,
                **common,
            )

        if request is not None:
            session = tp.get_session(db, request["session_id"])
            if session is None:
                print(f"corecycler service: session #{request['session_id']} not found", file=sys.stderr)
                return EXIT_REFUSED
            automatic = False
        else:
            session = tp.pick_auto_resume_session(db)
            if session is None:
                print("corecycler service: no unfinished session to continue", flush=True)
                return EXIT_COMPLETED
            automatic = True
        sid = session.id
        svc.take_pause_request()
        # Decide reboot vs app exit BEFORE anything is written for this session.
        rebooted = _rebooted_since(db.latest_session_activity(sid))

        if automatic:
            used, limit = session.service_resumes, max(1, settings.service_max_auto_resumes)
            if used >= limit:
                _service_hold(
                    db,
                    sid,
                    f"Stopped continuing automatically after {used} automatic resumes of this session. "
                    "Check the log, then Resume.",
                )
                return EXIT_PAUSED
            tp.set_service_state(db, sid, resumes=used + 1, note="")
            tp.log_event(db, sid, f"Background service: automatic resume {used + 1} of {limit}", _read_boot_id())
            wait = max(0.0, settings.service_settle_seconds - uptime())
            if wait > 0:
                print(f"corecycler service: waiting {wait:.0f} s for the desktop to settle", flush=True)
                if not _settle(wait, sleep, svc.take_pause_request):
                    _service_hold(db, sid, "Paused from the app before the automatic resume started.", pause=True)
                    return EXIT_PAUSED
        else:
            tp.set_service_state(db, sid, resumes=0, note="")

        limits = svc.parse_limits(session.limits_json)
        if rebooted and limits:
            from corecycler.tuner import retest as rt
            from corecycler.tuner.session_limits import (
                LimitsBefore,
                chosen_limits,
                lowered,
                not_raised,
                reapply_recorded,
            )

            fmax, power = (read_limits or rt.read_limits)()
            chosen = chosen_limits(TunerConfig.from_json(session.config_json))
            lower, unknown = lowered(limits, chosen, {"fmax_mhz": fmax, **power})
            approved = request is not None and request.get("limits_approved") is True
            why = not_raised([] if approved else lower, unknown)
            if why:
                _service_hold(db, sid, why)
                return EXIT_PAUSED
            ok, lines = reapply_recorded(
                limits,
                LimitsBefore("cpu", read=read_limits, zen=zen),
                lambda wanted: svc.reapply_limits(wanted, zen=zen, read=read_limits),
            )
            for line in lines:
                print(f"corecycler service: {line}", flush=True)
                tp.log_event(db, sid, f"Background service: {line}", _read_boot_id())
            if not ok:
                _service_hold(
                    db,
                    sid,
                    "The session's Fmax/power limits could not be restored after the reboot, so it was "
                    f"not resumed under different conditions ({lines[-1]}). Restore them, then Resume.",
                )
                return EXIT_PAUSED

        print(f"corecycler service: resuming session #{sid}", flush=True)
        if request is not None and request.get("limits_approved") is True:
            common["limits_approved"] = True
        return run(None, sid, False, **common)
    finally:
        if own_db and db is not None:
            db.close()
        lock.unlock()


_OUTCOME_NOTES = {
    EXIT_COMPLETED: ("Tuning complete", "The session finished and confirmed a profile.", "normal"),
    EXIT_PAUSED: ("Tuning paused", "The tuner stopped for attention — check the log.", "critical"),
    EXIT_QUARANTINED: ("Tuning quarantined", "The profile is unsafe; cores forced to stock.", "critical"),
    EXIT_ENGINE_ABORTED: ("Tuning aborted", "The engine stopped itself — check the log.", "critical"),
}


def _notify_outcome(code: int) -> None:
    note = _OUTCOME_NOTES.get(code)
    if note is None:
        return
    try:
        if not load_settings().notify_on_completion:
            return
        from corecycler.notify import desktop_notify

        title, body, urgency = note
        desktop_notify(title, body, urgency=urgency)
    except Exception as e:
        print(f"notification failed: {e}", file=sys.stderr)

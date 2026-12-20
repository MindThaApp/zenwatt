# ZenWatt for Windows: spec

Status: approved by the owner on 2026-12-20 (answers in section 6). Slice 1 (read-only) is being built. Ledger row 351.

## 1. What it is

A standalone Windows app that finds each core's stable PBO Curve Optimizer (CO) offset. It tests one core at a
time at full single-core boost, steps the offset, and keeps a value only after it passes. It is the Windows
counterpart of the Linux ZenWatt in this repo. It is **not** a page inside PC Power Portal.

Target first: AMD Zen 4 and Zen 5 desktop (Raphael, Granite Ridge). The owner's Ryzen 9 9900X (Gigabyte X870 EAGLE
WIFI7, Windows 11 Insider 26300) is the test PC.

## 2. Reuse, don't rebuild

| Need | Reuse | Do not add |
|---|---|---|
| Per-core stress cycling, stress programs, error detection | **CoreCycler** (sp00n, v0.11.0.3), run as an external tool with a config the app writes per step. Its own Automatic Test Mode stays off; ZenWatt owns CO. | a new stress engine |
| Tuner logic | **Linux ZenWatt** `tuner/engine.py`, `tuner/state.py`, `docs/tuner-state-spec.md`: coarse/fine search, confirm, back-off, hardening, write-ahead journal, CO=0 floor, resume-crash circuit breaker, crash attribution and isolated crash hunt. Ported to C# with the same transition table and the same invariant tests. | a new search design |
| SMU command ids, CO encoding, core-slot mapping | ZenWatt `smu/commands.py` (Granite Ridge: RSMU, set CO `0x06`, set all `0x07`, get CO `0xD5`, range -50..+10, fuse `0x304A03DC`) and `smu/driver.py` harvested-core rules | a new command table |
| Kernel access | **PawnIO 2.2.0** (already installed), opened as the `\\?\GLOBALROOT\Device\PawnIO` device the way LibreHardwareMonitorLib does (`PawnIOLib.dll` is not installed on the test PC), with the signed **RyzenSMU** module (`ioctl_send_smu_command`, `ioctl_get_smu_version`; uses the RSMU mailbox `0x3B10524/570/A40` on Granite Ridge). The signed **AMDFamily17** module gives `ioctl_read_smn` (families 17h-1Ah) for the core-disable fuse. Both modules are taken from LibreHardwareMonitorLib 0.9.6's embedded resources. Take the `Global\Access_PCI` mutex around every call. | a new driver, WinRing0, Ryzen Master's driver |
| Driver install, checks, helper process | PC Power Portal: `PawnIoInstaller` + `PawnIoVerifier` (pinned hash, signature check), `Win32NativeDriverHealth` (PawnIO service state, `AMDRyzenMasterDriver*` detection), SensorHost pipe pattern (`PipeServer`, `HostCrashLog`), `CrashDiagnostics` | new installer or IPC |
| Sensors (clock, temp, power) | LibreHardwareMonitorLib 0.9.6, as in PPM's SensorHost | new sensor code |
| Crash and WHEA evidence | Windows event log: Kernel-Power 41, BugCheck 1001, EventLog 6008, WHEA-Logger 18/19 | |

Shared code from PPM moves into a small shared library, not a copy.

## 3. Architecture

- **ZenWatt.exe**: WinUI 3, .NET 10, runs unelevated. All UI.
- **ZenWatt.Smu.exe**: elevated helper, the only process that talks to PawnIO. Named-pipe API, PPM pattern. It
  accepts only: read CO (all cores), set CO for one core, reset all to 0, read SMU version and CPU id. It refuses
  every other SMU message id, any value outside the CPU's range, and any value past the user's floor (default -30).
- **Boot task**: a scheduled task at startup (SYSTEM) runs `ZenWatt.Smu.exe --boot-check`. It reads the crash
  evidence first and only then decides what to apply (see 4).
- **Data**: SQLite in `%LOCALAPPDATA%\ZenWatt\` (WAL, `synchronous=FULL`): sessions, per-core state, test log,
  CO journal, per-core history. Export to CSV/JSON. Nothing is written outside that folder and the task.
- **Distribution**: installer/portable build first. A Store build needs the elevated helper and driver access, which
  the Store has refused before; see open questions.
- **Owner builds use the tidy portable layout**: the folder root holds only the launcher `ZenWatt.exe`, `README.txt`,
  `WHAT-TO-CHECK-<version>.txt` and one `app\` folder with everything else (the real `ZenWatt.exe`, `smu\`, runtimes).
  Never hand out the flat build output. Build it with the Portal Apps `New-TidyPortableLayout.ps1` script from a
  Release build without `.pdb` files, then check the root listing, the leak scan and a launch. The helper path is
  `AppContext.BaseDirectory\smu\`, so it moves into `app\` with the app.

## 4. Safety

1. **CO changes are reversible.** SMU CO writes live in runtime state only and reset on every reboot. BIOS PBO and
   NVRAM are never touched. "Reset all to 0" and a Panic button (all cores to stock) are always available while the
   helper runs.
2. **No write without an explicit user action.** A write happens only after the user starts a tuning session or
   presses Apply for one core. Each starts with a one-time consent sheet showing the exact values per core.
3. **Write-ahead journal.** Each (core, value) is flushed to disk *before* it goes to the SMU, and marked survived
   only after the test with it resident passes.
4. **Permanent only after a pass.** "Permanent" means the boot task re-applies the profile at startup. Only values
   that finished confirmation (ZenWatt phases CONFIRMED / HARDENED) can go into the boot profile, and only when the
   user presses "Use at startup". The app also shows the values to type into the BIOS for the user's own use.
5. **Crash detection and automatic rollback.** On boot the task checks: un-survived journal rows plus an unexpected
   shutdown (Kernel-Power 41 / 6008 / BugCheck) since the last clean session. If found, it applies **nothing** this
   boot, marks the crashed (core, value) as a hard fail bound, and the tuner backs off past it (ZenWatt crash
   attribution rules, WHEA-named cores first).
6. **Boot-loop guard.** Two boots in a row that end in a crash with the boot profile applied disable the boot profile
   and fall back to stock (CO from BIOS). The resume-crash circuit breaker from ZenWatt pauses a tuning session after
   repeated crash-resumes with no passed test between them. Resume waits 120 s after boot so Windows does not count
   three quick crashes as failed boots and open recovery.
7. **Ryzen 9000 can freeze instead of resetting.** The user must power-cycle; the next boot still sees the crash.
   The app says this plainly before a session starts.
8. **Core mapping must be proven.** The 9900X has 2 CCDs with 6 of 8 cores live. A wrong slot map writes CO to the
   wrong core. ZenWatt reads each CCD's core-disable fuse over SMN (`0x304A03DC + (ccd << 25)` on Granite Ridge).
   The RyzenSMU module cannot read that address, but the AMDFamily17 module's `ioctl_read_smn` can. If the fuse
   cannot be read, or its live-slot count disagrees with Windows, per-core writes stay blocked with a reason.
9. **Conflicts.** Writes are blocked while Ryzen Master or its driver is running, or while another tuning tool holds
   the SMU. PPM's sensor helper can stay; the mutex serialises access.
10. **Limits, stated in the app.** Passing tests lowers risk but does not prove stability. CO interacts with BIOS PBO
    limits, EXPO and the memory controller. Tests stress the CPU at full boost; temperature stop at 95 °C, and the
    tuner fails closed with no temperature sensor.

**Test plan.** Unit tests: the full ZenWatt transition table and invariants, the state model, journal and boot-check
logic with fake event logs. The 9900X is the only real test PC: read-only steps first (SMU version, CO read), then
one-core writes, run only with the owner's go and never while the owner is using the PC. No stress or CO write runs
before this spec is approved.

## 5. Screen and state model

One hero surface: a 12-core grid (two CCD blocks) showing each core's current, best-passed and failed values, phase
and last result. Signature interactions: click a core for its history timeline; a live strip for the core under test
(clock, temperature, power, time left); a session bar with Start / Pause / Panic. Follows the Portal design guide:
own layout (no plain left pane), Settings > Appearance, smooth motion, and the section 8 checklist before a build.

Rules applied word for word:
- **Every control works in the state it is shown in.**
- **All text is selectable and copyable.**
- **No description text under buttons.**

One explicit, unit-tested state model. Each state has one honest status line, one primary action, and only working
controls; others are hidden or disabled with a reason tooltip.

| State | Status line (example) | Primary action | Other controls |
|---|---|---|---|
| NoDriver | "PawnIO driver is not installed." | Install PawnIO (PPM installer flow) | history (read-only) |
| DriverStopped | "PawnIO is installed but its service is stopped." | Start service | history |
| UnsupportedCpu | "This CPU (name) has no supported Curve Optimizer access." | Copy details | stress-only test, history |
| CoreMapUnproven | "Core layout could not be proven; per-core writes are off." | Copy details | stress-only test, history |
| Conflict | "Ryzen Master is running; close it to change CO." | Recheck | read CO, history |
| ToolMissing | "CoreCycler is not set up." | Get CoreCycler | read CO, history |
| Ready | "Ready. CO now: from BIOS / ZenWatt profile." | Start tuning | per-core Apply, reset, history |
| Testing | "Core 7 at -18: 3 of 6 min, 5.4 GHz, 78 °C." | Pause | Panic, live strip |
| Paused | "Paused by you / for heat / after repeated crashes." | Resume | Panic, reset, history |
| CrashRecovered | "Crash at core 4, -22 last boot. Rolled back; nothing applied this boot." | Resume tuning | view evidence, Copy details, history |
| Done | "All 12 cores confirmed." | Use at startup | export, BIOS values, history |

Error details always show in a selectable box with a "Copy details" action.

## 6. Owner decisions (2026-12-20)

1. **License:** free and open source, GPL-3.0. Porting the Linux ZenWatt code is fine. CoreCycler (CC BY-NC-SA 4.0)
   is fetched or pointed to, not sold.
2. **Distribution:** installer and portable first; a Store attempt later.
3. **Floor:** -30 by default.
4. **Startup apply:** a scheduled task.
5. **First build reports** the BIOS CO/PBO baseline and the WHEA/bugcheck history.
6. **Ryzen Master:** kept on the PC; ZenWatt blocks SMU access while it runs and recommends removing it. ZenWatt never
   uninstalls it.
7. **Scope:** Zen 4 (Raphael) and Zen 5 (Granite Ridge) desktop only at first.

## 7. Slices

1. **Read-only (this slice):** CPU and SMU detection, PawnIO and Ryzen Master detection, BIOS CO baseline per core
   (`0xD5` reads), PBO scalar, Fmax and Zen 5 PPT/TDC/EDC limits (PM table), proven core map from the fuse,
   WHEA/bugcheck history, the state model with one status line per state, and a copyable report. The helper accepts
   only read commands; there is no write path in the code.
2. **CoreCycler integration, stress only (done 2026-12-20):** ZenWatt runs the user's own CoreCycler (not bundled; no
   CoreCycler code in ZenWatt; credit and link in About). The owner chose this route on 2026-12-20; ZenWatt stays free,
   with no paid features and no ads.
   - **Work copy:** CoreCycler writes its config, logs and the test program's settings into its own folder, so ZenWatt
     copies only what a test needs (script, configs, helpers, `tools\APICID.exe`, the chosen test program) into
     `%LOCALAPPDATA%\ZenWatt\corecycler\` (marked with `.zenwatt-workspace`) and never writes into the user's folder.
     CoreCycler's Curve Optimizer and voltage tools (`tools\pbocli`, `PBO2Tuner`, `IntelVoltageControl`, ...) are never
     copied, so the copy cannot change firmware values whatever its config says.
   - **Forced config:** built from the copy's own `default.config.ini`; Automatic Test Mode, resume-after-crash (its
     scheduled task), the Windows event log source (admin), the update check, beeps and window flashing are forced off;
     one pass, skip a core on error, WHEA checks on. The runner refuses to start if any forced value is missing.
   - **Run:** after an explicit Start; unelevated, hidden console, started through `cmd.exe` so CoreCycler has no ZenWatt
     window to change. Progress and per-core results come from CoreCycler's log; the System log is checked for WHEA
     records every 10 s. Stop ends the host and any process started from the work copy, nothing else.
   - **Crash watch:** each run has a record in `%LOCALAPPDATA%\ZenWatt\stress\`. A record still "Running" whose process is
     gone is reported on the next start with the bugcheck or unexpected restart that followed and the core under test.
   - **States:** NotSetUp, FolderInvalid, ProgramMissing, OtherTestRunning, Ready, Preparing, Running, Stopping, Passed,
     ErrorsFound, StoppedByUser, Failed, CrashedDuringTest; each with one status line and one primary action
     (`StressStateModel`, unit-tested).
   - CO values stay read-only in this slice. A write test, when needed, uses only the volatile SMU path and needs the
     coordinator's OK first; the ACPI/WMI path is not used.
3. Tuner port with the journal, CO writes, crash recovery and the boot task. Not started; it needs a new go after the
   owner's baseline read and a full stability run at the BIOS values.
   - **Ryzen Master (owner's options, 2026-12-20).** While Ryzen Master runs, the status line says why SMU reads and
     writes are refused ("Ryzen Master is running (...). It uses the same SMU; ZenWatt waits until it is closed.") and
     the strip offers:
     - **Open Apps (uninstall):** opens Settings > Apps > Installed apps (`ms-settings:appsfeatures`). ZenWatt never
       uninstalls anything.
     - **Open Task Manager:** starts `taskmgr.exe`.
     - **Close and stop it starting automatically:** after a confirmation dialog that lists each change, closes only
       Ryzen Master processes whose image lies in Ryzen Master's own install folder, and turns off its autostart: its
       `Run` key value(s) and startup-folder entry (disabled through `StartupApproved`, not deleted) and the start type of
       its own services (`AMDRyzenMasterDriverV*` and its app service) set to Manual. Before any change, ZenWatt records
       every previous value (key, value name, data, service start type) in its own settings file.
     - **Restore Ryzen Master startup:** shown only when that record exists; puts back exactly the recorded values and
       nothing else, then clears the record. Reinstalling Ryzen Master also resets its startup.
     - Each change needs administrator rights where Windows requires them, is logged, and never touches another
       program's entries. Unit-tested state model: Ryzen Master running, closed but autostart on, autostart off by
       ZenWatt (restore available), not installed.

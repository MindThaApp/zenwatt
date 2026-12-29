<!-- markdownlint-disable MD013 -->

# Usage guide

## Quick start

1. Launch ZenWatt from the app menu, or with `zenwatt` (`corecycler` on NixOS). It opens
   read-only. Curve Optimizer and power changes need permission once: click **Set up
   hardware access** in the status bar ([Device access](installation.md#device-access)).
   Clock stretch and per-core power need a run as root.
2. The CPU topology (cores, CCDs, SMT, X3D) is detected automatically.
3. In the **Stress Test** tab, select a backend -- use stress-ng if mprime is not
   installed. A backend that is not on PATH (mprime and y-cruncher are extracted
   tarballs, and `sudo` drops your shell's PATH) is not a dead end: ZenWatt offers
   any copy it finds and remembers the one you pick. `corecycler doctor` shows every
   tool and where it resolved from.
4. The default preset is **Standard** (10 min/core, 1 cycle); adjust or pick another.
5. Click **▶ Start** and watch the core grid: each core lights up as it is tested,
   turning green (passed) or red (failed). The Results tab shows per-core detail.

This guide writes commands as `corecycler ...`. After `install.sh` the command is `zenwatt ...`.

### What counts as passed

A core only passes when its whole test ran and nothing went wrong. A core counts as **not
tested** when the test was stopped, when the stress tool quit early or could not run, or when
the PC slept: sleep resets the Curve Optimizer and power values, so the run ends there. The
Auto-Tuner then puts its values back and pauses.

### Test mode presets

| Preset | Time/Core | Cycles | Variable Load | Idle Test | Use Case |
|---|---|---|---|---|---|
| Quick | 2 min | 1 | No | No | Fast screening, rough check |
| Standard | 10 min | 1 | No | No | Initial CO tuning |
| Thorough | 30 min | 2 | No | 5s between | Validation after tuning |
| Full Spectrum | 20 min | 3 | Yes | 60s + 10s between | Comprehensive stability proof |
| Custom | User-defined | User-defined | Optional | Optional | Fine-tuned testing |

## Finding optimal CO values (manual)

The manual workflow for tuning AMD PBO Curve Optimizer:

1. **Set conservative starting CO values in BIOS** (e.g. -15 all-core) -- your baseline.
2. **Run a screening pass**: mprime, SSE, Small FFTs, Standard preset
   (~`10 min x core_count`).
3. **Identify failing cores** -- those that cannot sustain -15 at full single-threaded
   boost.
4. **Reduce CO for failing cores** in BIOS (e.g. -15 to -10, or less); leave passing
   cores at -15.
5. **Repeat** until all cores pass.
6. **Extended validation**: switch to Thorough or Full Spectrum -- the variable-load and
   idle tests catch instability sustained load misses.
7. **Test other instruction sets**: SSE produces the highest clocks and is most
   sensitive; AVX2 exercises different execution units and can expose other failures.

The **Auto-Tuner** (below) automates this whole loop via runtime SMU writes, with no
per-step reboots.

## Curve Optimizer tab

Direct SMU access for reading and writing per-core CO offsets at runtime (requires
`ryzen_smu`). **Read All CO** shows the current offsets; **Apply** (per core) and
**Apply All New Values** ask before writing. **Reset All to 0**, **Backup Current CO** and
**Restore Backup** work within a session, **Dry Run** logs writes without touching hardware,
**Save CO Profile** and **Load CO Profile** use a JSON file shared with the Auto-Tuner's
Export Profile and the History tab's "Load to CO Tab", and **Load tuning result** fills the
new values from a saved result without writing them.

All values written here are **volatile** and reset on reboot; set them in BIOS, or
use a profile at boot, to make them permanent. For Zen 2 (no Curve Optimizer) the tab shows
"Connected (no CO support)". PBO limits and scalar are in the Power & Clocks tab.

### Trust CO writes (CPUs without CO read-back)

On some CPUs the SMU accepts Curve Optimizer writes, and they take effect, but the CO
*read* command returns garbage (seen on Strix Halo, which always reads
back 525). Every write then fails read-back verification and the Auto-Tuner pauses with
"Baselines could not be restored". Trust mode works around this:

- An SMU-accepted write is **assumed applied**. Read-back is skipped and the value is
  recorded in a shadow store (`~/.local/share/corecycler/co_shadow.json`, tagged with
  the kernel boot id and discarded after a reboot, when CO resets to 0).
- Reads (the Current CO column, the tuner's inherit and drift checks) return the values
  this app last wrote this boot, or 0 when nothing was written. BIOS CO values are not
  visible.
- A write the SMU rejects still fails as before.

Turn it on with the **Trust CO writes** checkbox on this tab, `--trust-co-writes` on
`corecycler tune` / `corecycler resume`, or `CORECYCLER_TRUST_CO_WRITES=1`. While it is on,
the status bar shows a warning.

**Risk:** values are not verified. If the firmware silently ignores or changes a value,
nothing notices, and a tuner verdict may refer to an offset that was never resident. Use
it only on CPUs whose read-back is known to be broken, never as a way around a real
write failure.

**Re-apply:** *Re-apply every N min* (`--co-reapply-minutes N`, default Off) re-sends the
non-zero shadow values every N minutes, for example to restore them after S3 sleep, which
resets CO without a reboot. A re-apply never runs across a reboot, and a rejected re-apply
is logged as a warning.

## Power & Clocks tab

Live APU power (STAPM, Fast PPT, Slow PPT as "now / limit" watts, plus Tctl) and every
setting of the separately installed [ZenSMU](https://github.com/brauliobo/zensmu) CLI
(`zensmu`, found on `PATH` or via `CORECYCLER_ZENSMU_BIN`). Without it the tab shows a
notice and its controls are disabled. Sections follow what `zensmu info` reports for the CPU;
unsupported ones stay greyed out with a note.

- **Profiles**: every power, PBO and clock setting lives in a profile (see
  [Profiles](#profiles-power--clocks-tab)): apply it now, try editor values without saving, or
  use it at boot. "Use at boot" writes `/etc/zensmu/active.toml` and ZenWatt's systemd units so
  the profile, its CPU clock limit and its iGPU startup cap apply at boot. After sleep,
  ZenWatt sets what was in force before the sleep again, also when you applied another profile since
  the start: the CPU clock limits if the "Use at boot" profile has clock limits or Curve Optimizer
  values, and the per-core Curve Optimizer if that profile has it. Three kinds of values are left out:
  those from a tuning run that crashed, those proven under a session's own limits only, and those that
  Rollback or Reset to boot set on a processor whose values cannot be read. OS power mode and Cores are only set by Apply. The
  iGPU re-check timer puts the cap back every N minutes when something reset it (0 turns it off).
  The enforced cap follows the profile applied last (Apply, Save & apply, auto-switch) until the
  next reboot: a profile's iGPU cap becomes the target, "Automatic" resets it to automatic and
  "Not set" leaves it. Try now pauses the re-check until the next Apply.
- **CPU figures**: **Read all** asks for the administrator password each time and reads every figure
  ZenSMU offers: power limits, factory limits, boost, temperatures, clocks, voltages, Curve
  Optimizer per core and Curve Shaper, with the time of the reading. It changes nothing, and what
  cannot be read says "not available". It also fills the "now" and Stock values in the profile
  settings. It needs the hardware access setup; an older helper has to be updated first.
- **Curve Optimizer**: where zensmu cannot read the offsets back, the tab says so instead of
  showing values. Offsets come from tuning results chosen in a profile.
- **Curve Shaper**: Zen 5 only, per tier and temperature band, plus reset.
- **Persistence**: shows the boot-profile status; enable, disable, enforce on/off. **Use at
  boot** in Profiles chooses what is saved.
  These apply at every boot, and zensmu's boot-loop crash guard blocks auto-apply after a
  crash during boot until it is cleared.
- **Undo**: rollback, reset to the boot baseline, reset to stock.

Every change first runs zensmu's own `--dry-run` and shows its planned operations in the
confirmation dialog; the real command runs only after you confirm. "Allow extreme values"
passes `--allow-extreme`. Writes need the privileges zensmu itself needs. Limits are volatile
and reset on reboot unless they are in the profile used at boot. The Auto-Tuner logs the reported limits
when a session starts.

## Auto-Tuner

The Auto-Tuner automates the entire PBO Curve Optimizer search via runtime SMU writes
(requires `ryzen_smu`). For each core it runs a coarse-to-fine search:

1. **Coarse search** -- from `start_offset` (default 0), step by `coarse_step`
   (default -5) toward `max_offset`, running a short test (`search_duration`, default
   60s) per step. A pass goes more aggressive; a fail bounds the limit.
2. **Fine search** -- from the last passing coarse value, step by `fine_step`
   (default -1) toward the failure point to narrow the exact limit.
3. **Confirmation** -- a longer test (`confirm_duration`, default 300s) validates the
   best offset. On failure, a **smart backoff** finds the nearest stable offset: a quick
   pre-confirm filter (`search_duration x backoff_preconfirm_multiplier`, default 2x), a
   **midpoint jump** after `midpoint_jump_threshold` (default 3) consecutive pre-confirm
   fails, then **binary search** to the boundary. Backoff stops at the BIOS baseline
   (from `inherit_current`), not zero -- unless the baseline itself crashes, in which
   case it descends toward CO=0 (see [Crash safety](#crash-safety)).
4. **Multi-core validation** (`auto_validate`, on by default) -- after every core is
   individually confirmed, a staged sequence catches failures invisible to per-core
   testing:
   - **Stage 1 -- per-core, all offsets live**: all confirmed offsets applied, each core
     stressed in turn. Catches shared-VRM power-delivery interactions.
   - **Stage 2 -- all-core simultaneous**: one pinned stress process per core at once
     for `validate_duration` -- full package-power worst case, per-core verdicts.
   - **Stage 3 -- alternating half-core load**: half loaded, half idle, then swap
     (split by CCD when available). Catches boost-ramp voltage transients.
   - **Stage 4 -- rapid transitions** (`validate_transitions`): fast load/idle cycling
     across all cores -- catches idle-to-boost instability.
   - **Stage 5 -- per-core spectrum** (`validate_spectrum`): bursts, load transitions
     and idle watch per core with all offsets live.
   - **Stage 6 -- all-core memory load** (`validate_memory`): one memory stressor
     (stressapptest) per core at once, all offsets live -- catches CO marginality
     that only appears under memory-controller load. Every copy of the test gets
     an equal share of the memory that is free at the start (`MemAvailable`, or what a
     cgroup memory limit still allows if that is less). 1 GB or a tenth, whichever is
     more, is kept for the system and the app; the numbers are logged. Skipped with a log if no memory stress tool is installed or the
     share falls below the 256 MB per-instance coverage floor; neither is a stability
     verdict.
   - **Stage 7 -- real-world soak** (`validate_soak`): no synthetic load; the kernel
     error stream is watched for `soak_duration_seconds` while the machine is used
     normally. Any hardware event fails it.

   A failing core is backed off by one `fine_step`, re-proven solo, and only the failed
   stage reruns. A stall, external kill, or unattributable machine check is an
   APPARATUS fault: the step retries without a verdict (up to `max_apparatus_retries`),
   never a back-off. Any back-off marks the pass dirty -- completion requires one final
   clean pass. If a failing core reaches its baseline with real failures persisting,
   the tuner reverts everything to baseline and PAUSES with an honest message instead
   of declaring completion. A reboot mid-validation with no attributable evidence is
   recorded as an unattributed incident; repeated incidents pause for your decision.
5. **Result** -- each core gets a confirmed, cross-validated best offset. Export it as
   JSON or load it into the Curve Optimizer tab.

### CO isolation

During per-core search the **only** non-baseline offset on the CPU is the core under
test -- all others are reverted to baseline before and after each test, so a crash is
never wrongly blamed on a different core. During multi-core validation isolation is
deliberately off (all confirmed offsets are live to test interactions); on a stage
failure or a partial SMU write, all cores revert to baseline before pausing.

### Crash safety

Hard crashes are expected during CO tuning -- that is how each core's limit is found. No
sequence of crashes, reboots, SMU faults, or resumes can leave the tuner re-applying a
configuration that crashes the machine. Three mechanisms enforce this:

1. **CO write-ahead journal** -- every CO value is recorded in SQLite *before* it is
   written to the SMU, and marked "survived" only after a test completes with it
   resident. So on the next launch the exact `(core, value)` live at crash time is known
   (whether or not a test was running, and including a crash during idle, baseline
   restore, post-test revert, or multi-core validation). Every un-survived offset is
   treated as a hard crash: a fail bound is set there and the core backs off past it.
2. **CO=0 is the only safe floor** -- the one state guaranteed stable is CO=0 (stock
   voltage). Crash backoff never settles past it, and if a core's *baseline* is what
   crashed, the baseline is descended toward 0 rather than re-applied -- so an unstable
   inherited baseline is escapable, not an infinite loop.
3. **Resume-crash circuit breaker** -- consecutive crash-resumes with no surviving test
   between them are counted (reset whenever any test completes). After
   `resume_crash_quarantine_threshold` (default 3), the tuner forces every core to CO=0,
   marks the session `quarantined` (never resumed automatically, and re-opened by hand
   only after a warning -- it then re-engages on offsets the machine has already
   survived, stock where it survived none), and surfaces an honest "unsafe on this
   machine" verdict. A machine that keeps dying on resume is
   bounded, not looped -- this holds during multi-core validation too.

An interrupted session is detected on next launch and offered for resume; resume
re-applies only journaled-safe baselines and re-engages one core at a time. A crash or
pause during validation is recoverable: on resume the tuner restores the persisted
validation cursor and continues at the exact stage and position it left off.

### Continue automatically after a crash

Tick **Continue automatically after a crash** in the Auto-Tuner settings (the app asks to
confirm) to run tuning in a background service, `corecycler-tuner.service`, instead of in
the window. The tuning then keeps going when the desktop crashes, and after a reboot it
continues on its own:

1. It waits until the desktop has settled (120 s after boot by default).
2. It restores CPU clock limits an earlier run left capped, then puts the session's
   recorded Fmax and STAPM/Slow/Fast limits back with ZenSMU (only values that were
   recorded at session start and differ now). If they cannot be restored, the session is
   not resumed under different conditions: it is left for you with the reason.
3. It resumes the newest mid-run session. A reboot backs off the core that was under test,
   exactly as a manual Resume would; without a reboot nothing is penalised.

Crash loops are bounded twice: the resume-crash circuit breaker above (3 consecutive
crash-resumes quarantine the session), and the service resumes one session at most 6
times on its own. After that it leaves the session alone; the unfinished-session panel
shows the reason and how many automatic resumes were used. Resume from the window resets
the count. Paused and quarantined sessions are never resumed automatically.

While the service tunes, the Auto-Tuner tab shows "Tuning runs in the background service"
and follows the session from the database. Pause asks the service to stop after the
current test; Abort stops the service, which reverts every core to its baseline. Start
Tuning, Resume and Re-test hand the session to the service while the option is on.
Only one tuner runs at a time: the window, a headless run and the service share one lock.

The service runs as you, never as root, with the same database, settings and logs as the
app, and needs the one-time hardware access setup. It records the trust-CO-writes and re-apply settings
and the tool paths found when it was installed or last started from the app. Its output
goes to the journal: `journalctl -u corecycler-tuner.service`.

To stop it, untick the option (while no session runs in the service), or run
`sudo systemctl disable --now corecycler-tuner.service` (a session it is running is
aborted, and its cores revert to their baselines). The headless equivalent of the
service is `corecycler service`.

### Per-core start values and session limits

**Per-core start values** gives each core its own start value instead of one for all
(`"start_offsets": {"0": -15, "1": -10}`; cores left out use the single start value).
Typed values are untested: each core searches from its value, a failure there counts as
a failed start, and only stock (0) is treated as proven until the core confirms.

**Session clocks and limits** sets Fmax and the STAPM/slow/fast power limits (all three or
none) before the session starts, or fills them from a profile (`"session_fmax_mhz"`,
`"session_power_w"`; 0 or empty = leave as is). The iGPU clock is set in the iGPU Tuning
tab, or with `"session_igpu_mhz"` in a `--config` file. If one cannot be
applied, the session does not start. The values are recorded with the session and its
tested setup, so the results are known to be proven at those clocks.

**Abort** puts Fmax and the power limits back to what they were before the session, once every core
is back at its own value. While a session is paused they stay set; Resume and then Abort puts them
back. Limits over 100 W ask for the administrator password. A finished session keeps them,
because its values were proven with them, and the page names the earlier values. Sleep or a restart
resets them; resuming the session sets them again. If a limit that the session did not set itself is
lower now than when the session started, the window asks first, and the background service waits and says why. If they could not be put back, a bar over the pages
says so and offers **Put back**. Limits you changed since, or that cannot be read, are never overwritten.

If ZenWatt closes unexpectedly during CPU tuning, a bar over the pages says at the next start which
core values are still set. **Put back** sets the values from before the tuning, then its earlier Fmax
and power limits. The bar does not appear after a restart, after a sleep that reset the values, or when you changed the values
yourself.

### Editing resume values

The unfinished-session panel lists each core's phase, its proven value and a
**Resume from** value. Change a value and press **Apply resume values** (not while a
session runs):

- Closer to 0 than proven: taken as known good; the core searches further from there.
- More negative than proven: untested; the core confirms it first and backs off if it
  fails. A confirmed core keeps its proven value as the back-off bound.

Values outside the CPU's range (-50..0 by default, or the driver's limits) are refused
and nothing is stored. Every edit is logged in the session events and the log, and the
table marks edited cores (untested ones as such).

### State machine

```text
NOT_STARTED -> COARSE_SEARCH -> FINE_SEARCH -> SETTLED -> CONFIRMING -> CONFIRMED
                                    |                       |            |
                                    v                       v            v (all cores)
                                 SETTLED              FAILED_CONFIRM   VALIDATION
                                                           |     S1 -> S2 -> S3 -> S4 -> S5 -> S6 -> S7
                                                           v      (fail: back off failing core,
                                                    BACKOFF (smart)    solo re-prove, rerun stage;
                                                    - pre-confirm      dirty pass => one final
                                                    - midpoint jump    clean pass before DONE)
                                                    - binary search
                                                    - baseline floor
```

### Configuration options

| Parameter | Default | Range | Description |
|---|---|---|---|
| Start Offset | 0 | -60 to +30 | Starting CO value for all cores |
| Coarse Step | 5 | 1-15 | Step size during coarse search |
| Fine Step | 1 | 1-5 | Step size during fine search |
| Max Offset | -50 | -60 to +60 | Most aggressive offset (auto-clamped to CPU generation) |
| Search Duration | 60s | 10-600s | Test duration per search step |
| Confirm Duration | 300s | 30-1800s | Test duration for the confirmation run |
| Validate Duration | 300s | 30-3600s | Test duration per multi-core validation stage |
| Max Confirm Retries | 2 | 0-5 | Retries before backing off from a value |
| Auto Validate | true | true/false | Run staged multi-core validation (stages 1-7) after all cores confirm |
| Backend | mprime | mprime/stress-ng/y-cruncher | Per-core stress backend (stressapptest runs only the memory stage and the Memory tab) |
| Mode | SSE | SSE/AVX/AVX2/AVX512 | Stress instruction set |
| FFT Preset | SMALL | SMALLEST/SMALL/LARGE/HUGE/ALL/MODERATE/HEAVY/HEAVY_SHORT | FFT size preset (mprime) |
| Test Order | sequential | see below | Core testing order |
| Stretch Threshold | 3.0% | 0-20% | Clock-stretch failure threshold (0 = off, requires root) |
| Abort on Consecutive Failures | 0 | >= 0 | Abort if N cores fail at start_offset (0 = off) |
| Resume Crash Quarantine Threshold | 3 | 1-20 | Crash-resumes (no surviving test between) before forcing CO=0 and quarantining |
| Allow Missing Thermal Sensor | false | true/false | Permit running with no readable temperature sensor (false = fail closed) |
| Inherit Current CO | false | true/false | Read current SMU offsets as starting points |
| Mixed Workload | false | true/false | Rotate search and confirm slots through several workloads (see below) |
| Mix Segment Seconds | 20 | 10-300 | Longest segment of a mixed slot (`mix_segment_seconds`) |
| Mix Workloads | all | ids | Which rotation members run: `mprime-sse`, `mprime-avx2`, `stress-ng-matrixprod`, `stress-ng-fft`, `stress-ng-int64`, `stress-ng-l1cache`, `y-cruncher` (`mix_workloads`) |
| Test at Lower Clock Speeds | off | 10-100 % steps | Run confirm at clock caps, any list such as `[100, 80, 60, 40]` or `[100, 90, 75, 50, 30]` (`frequency_steps`) |
| Clock wobble | off | 0-50 % | Moves the clock limit of the core under test at random (`clock_wobble_pct`) |
| Clock sweep | off | from 10-100 % | Walks the clock limit between this and 100 % instead of fixed steps (`clock_sweep`, `clock_sweep_min_pct`) |
| Time per Clock Step | 0 | 0, 10-3600 s | Seconds each step runs; 0 splits the confirm duration across the steps (`frequency_step_seconds`) |

Abort on Consecutive Failures, Resume Crash Quarantine Threshold and Allow Missing
Thermal Sensor are not in the panel: set them in the JSON that `corecycler tune
--config` loads. The same file takes `backoff_preconfirm_multiplier` (2.0) and
`midpoint_jump_threshold` (3).

### Mixed workload

With **Mixed workload** on (`"workload_mix": true`), every search and confirm slot
is split into short segments that run different workloads on the same pinned core,
in this order:

1. mprime SSE, small FFT
2. mprime AVX2, small FFT
3. stress-ng, one method per turn: `matrixprod`, `fft`, `int64`, then the cache-heavy
   `l1cache` stressor (all with `--verify`)
4. y-cruncher (`BKT`), only when it is installed

The rotation repeats until the slot's time is used up; the total slot time stays the
configured search or confirm duration. Segments are at most `mix_segment_seconds`
long, shorter when that lets every tool run once in a short slot, but never under
10 s. Tools that are not installed are skipped; if none is, the configured backend
runs as before. A failure in any segment fails the slot, and the message starts with
the segment's workload (for example `stress-ng fft: stress-ng error: ...`). Start-up
and apparatus faults stay non-verdicts, as for a single backend. Hardening tiers and
multi-core validation keep their own workloads.

### Test at lower clock speeds

Some marginal offsets only fail at lower clocks. With **Test at lower clock speeds**
on (`"frequency_steps": [100, 80, 60, 40]`), each confirm slot is split equally
across those steps, or, with `frequency_step_seconds` set, each step runs that long
(the confirm then takes steps x seconds). The Timing box shows a rough run-time estimate. For a step below 100 % the core's logical CPUs get
`scaling_max_freq` capped to that share of `cpuinfo_max_freq` (never below
`cpuinfo_min_freq` or the current `scaling_min_freq`). A failure at any step fails the
confirm (the usual back-off follows) and names the step, e.g.
`mprime SSE SMALL at 60% clock: ...`. With Mixed workload also on, each step runs the
rotation. The clock-stretch check is skipped for a capped confirm slot, because
APERF/MPERF stretch is measured against the uncapped clock.

The original limits are written to `~/.local/share/corecycler/freq_caps.json` before
any cap, and put back after each step, on stop, pause, abort and exit. If the app dies
while a cap is live, the next start restores it. When the limit cannot be written
(no root, no cpufreq) or the driver ignores it, the confirm runs at full clock and the
log says why; the verdict is not affected.

### Clock wobble and sweep

Two options next to the clock steps add clock movement to the confirm slots of the
core under test (only that core; the others keep their clocks):

- **Clock wobble** (`"clock_wobble_pct"`, 0 = off): every 2-6 s the cap moves to a
  random value within that many percent of the current step's target (for example
  80 % +/- 5 %), clamped to 10-100 %.
- **Clock sweep** (`"clock_sweep": true`, `"clock_sweep_min_pct"`, default 40): the
  fixed steps are replaced by a random walk across `[min, 100] %` for the whole
  confirm, re-targeted every 2-6 s.

Both use the same `scaling_max_freq` cap and record as the clock steps, so the original
limits are always restored (also after a crash). A failure names the cap it happened
at, e.g. `... (clock cap at 63% when it failed)`. The run-time estimate does not change.

### Re-test only what changed

When a session finishes with every core confirmed and validation passed, it saves the
tested setup: each core's offset, Fmax (`zensmu pbo get`), the STAPM/Slow/Fast limits,
the test recipe (workloads, clock steps, durations, hardening tiers, validation stages)
and the system (BIOS, kernel, CPU, zensmu and app versions). Older snapshots are kept.

Next time the tab opens, **Changes since last tested setup** compares that snapshot
with now (and with the settings in the panel) and suggests only the tests the changes
need, all ticked, with a time estimate:

| Change | Suggested tests |
|---|---|
| BIOS, kernel or CPU | every core, full recipe, plus validation; a full new tune is recommended |
| Fmax raised (or unreadable on one side) | every core: confirm + hardening; validation |
| Fmax lowered, power limits changed | validation only |
| A core's applied CO differs from the tested value | that core: confirm + hardening at the new value; validation |
| Workloads added | every core: confirm with only the added workloads |
| Clock steps added | every core: confirm at only the added steps |
| Longer confirm / hardening slot | confirm / every hardening tier again |
| Hardening tier added | only that tier |
| Validation stage turned on or made longer | only that stage |
| Something removed or shorter | nothing |

**Re-test changes** starts a re-test session: no search; each core starts from its
tested value (or the edited one) and runs only the ticked tests. A failed confirm or
hardening tier backs off toward stock by fine steps and confirms again, as in a full
tune, so no unproven value is left applied. During a per-core slot the other cores sit
at stock (isolation, as in a tune); during validation every core holds its value. A
clean finish saves a new snapshot; anything left unticked stays listed next time.
Curve Optimizer values at stock everywhere (after a reboot) are not treated as edits.

Headless: `corecycler retest --dry-run-plan` prints the plan; `corecycler retest` runs
it (all suggested tests). Without `--config F` the tested session's settings are used.

### How each backend uses Mode and FFT Preset

**Mode** (SSE/AVX/AVX2/AVX512) and **FFT Preset** mean different things per backend:

- **mprime** -- Mode selects the torture-test instruction set and FFT Preset sets the FFT
  size range. `SSE` with Small FFTs is the most sensitive, highest-boost combination.
- **stress-ng** -- Mode selects the CPU stressor method; FFT Preset is ignored.
- **y-cruncher** -- y-cruncher has no instruction-set switch: the instruction set is fixed
  by the per-microarchitecture binary it auto-selects for your CPU. Mode instead chooses
  which of y-cruncher's component tests run (FFT Preset is ignored):
  - `SSE` -- `BKT` only (scalar-integer Basecase/Karatsuba): the lowest-power,
    highest-boost, most CO-sensitive test.
  - `AVX` -- `BKT, BBP, SFTv4, SNT, SVT` (adds the AVX compute and small in-cache tests).
  - `AVX2` / `AVX512` -- all algorithms, including the memory-bandwidth transforms
    (`FFTv4, N63, VT3`). Because y-cruncher auto-selects a supported binary, `AVX512` mode
    runs the strongest instruction set your CPU actually has and never crashes on a
    non-AVX512 chip.

### Test orderings

| Order | Strategy | Best for |
|---|---|---|
| sequential | Finish each core completely before the next | Simple, easy to follow |
| round_robin | One test per core per round | Partial results for all cores sooner |
| weakest_first | Prioritize cores closest to confirmation | Finish nearly-done cores first |
| ccd_alternating | Alternate CCDs, prioritize the CCD with fewest confirmed | Balanced thermal coverage |
| ccd_round_robin | Round-robin within each CCD, alternating CCDs | Best thermal profile -- each core cools while the other CCD is tested |

### Tips

- **mprime, Small FFTs, SSE** is the gold standard for CO testing -- highest single-core
  clocks and the most sensitive error detection (rounding checks, SUMOUT verification).
- The default `max_offset` of -50 suits Zen 4 and is Zen 5's firmware limit (a
  deeper request is clamped); Zen 3/3D are clamped to -30 automatically.
- A typical 16-core run takes ~2-4 hours plus several hours of staged validation (stages 1-7 include an all-core memory-load stage and a 30-minute real-world soak).
- If many cores fail at the starting offset, enable **abort on consecutive failures**
  (e.g. 3) -- it usually means BIOS PBO needs adjusting first.
- **Multi-core validation** is the key differentiator from manual testing: a core stable
  in isolation may fail when all cores draw power at once. If validation keeps backing
  off and restarting, the VRM may not support the aggregate profile -- reduce
  `max_offset` or test fewer cores.

During an active tuner session the config snapshot is taken at start, so mid-run UI
changes have no effect; the Curve Optimizer tab and manual **▶ Start** are locked to
prevent SMU conflicts. Every session is saved in SQLite (config, per-core progress, and
each test result); starting a new session never deletes old ones.

## Recommended settings

| Scenario | Backend | Mode | FFT Preset | Preset |
|---|---|---|---|---|
| Quick screening | stress-ng | SSE | -- | Quick |
| Initial CO tuning | mprime | SSE | Small | Standard |
| Thorough validation | mprime | SSE | Huge | Thorough |
| Comprehensive stability | mprime | SSE | All | Full Spectrum |
| AVX2 validation | mprime | AVX2 | Heavy | Standard |

## Understanding results

Core grid colors -- **blue**: testing now; **green**: passed/confirmed; **red**: failed;
**amber**: tuner smart-backoff; **gray**: pending; **purple**: memory stress (all cores
at once).

| Error type | Meaning | Typical cause |
|---|---|---|
| MCE (Machine Check Exception) | Hardware-level CPU error (sysfs or dmesg) | CO too aggressive -- voltage too low for the requested frequency |
| Computation | Stress test got a wrong result (rounding, sumout, mismatch) | CO too aggressive -- subtle numerical instability |
| Idle instability | MCE during an idle/C-state transition | CO unstable during voltage ramp-up from deep sleep |
| Load transition | Error during a variable-load stop/start | Voltage regulation insufficient during rapid load changes |
| Timeout | Stress process stopped responding | Possible instability hang (sometimes benign) |
| Crash | Stress process terminated unexpectedly | Core instability causing instruction faults |

**MCE errors are the most serious** -- the CPU detected an actual hardware-level error;
reduce that core's CO (make it less negative). **Computation errors** are the most common
CO-tuning failure. **Idle instability** is caught by the idle test phase and is a failure
mode sustained-load tests miss entirely.

## Profiles (Power & Clocks tab)

The top of the Power & Clocks tab holds the one list of profiles. A profile is a named set of settings: STAPM, Slow and Fast PPT, Fmax, the iGPU clock cap (or automatic), the OS power mode, and in folded sections the other power limits (APU Slow PPT, SoC TDC/EDC, firmware mode), time constants and temperatures (STAPM and Slow PPT time, skin temperatures, Tjmax), PBO (PPT, TDC, EDC, scalar), cores and the tuned CPU and iGPU results. Every setting can be **Not set**, which leaves it on the chip as it is. The grey "now" label beside each setting shows what the chip runs right now.

- **Tuning results** lists every tested setup the tuner saved (named "CPU @ <clock> MHz (<date>)") plus iGPU results and a built-in "Stock" for each. Rename and Hide only change a label in `~/.local/share/corecycler/profiles/results.json`; the tested data is never touched.
- **Profiles** live in `~/.config/corecycler/zensmu-profiles/`: each is a ZenSMU TOML plus a `<name>.zenwatt.json` beside it for what ZenSMU cannot hold (CPU clock limit, iGPU clock, OS power mode, chosen results, cores). A new install has only the built-in Stock; use **New** or **Duplicate** to make your own, since good limits depend on the processor. Names are unique, and saving a profile never replaces a different one. Profiles from older versions (`~/.local/share/corecycler/profiles/workloads.json`) are copied in once on the first start; the old file is left as it was.
- **Apply** sends the selected profile now; **Try now** sends the editor values without saving them; **Save**, **New**, **Duplicate**, **Rename**, **Delete** (to the Trash), **Export** and **Import** manage the files. **Use at boot** applies the selected profile at every boot and after sleep; **Stop at boot** turns that off.
- A profile is **Proven** when its Fmax and iGPU cap stay within the clocks its chosen results were proven at (Stock is always fine; an automatic iGPU clock counts as the card maximum). Otherwise it is **Unproven**; hover the badge for the reasons.
- **Apply** shows the planned steps and asks first. Lowering clocks applies power limits and clocks first and the core offsets last. Raising clocks applies the offsets first, then the clocks and limits, so deep offsets never meet a higher clock. If any step fails, the app rolls back. Unproven profiles need an extra "Apply anyway" confirmation, and nothing can be applied while a tuning session is running.
- **Stock** is always the first entry. It is built in, read-only, and never saved as a file; Duplicate makes an editable copy. Its power limits are this PC's own firmware defaults: ZenWatt records them once per restart, if you open it within 10 minutes and nothing has set power values yet (no boot profile that does, no change by ZenWatt). Until a recording exists, Stock cannot be applied. Power changes made by other tools in that window cannot be seen, so a reading taken after one may be wrong. Stock used as the boot profile makes no power writes at all.
- **Auto-switch** (off by default) applies a profile when a listed program starts or stops. Rules match a process name or command line (case-insensitive substring or `*` glob; separate alternatives with `|`). A change must hold for two checks (about 6 seconds) before it is applied. It never switches while tuning and never applies an Unproven profile.

## iGPU tuning

The **iGPU Tuning** tab (and `corecycler igpu-tune`) searches the iGPU Curve Optimizer
value of APUs whose zensmu supports it (Strix Halo / Radeon 8060S). A wrong value hangs
the graphics chip: the screen can freeze, the desktop can restart and open apps may
close. The search is therefore small and careful, and Start first shows a caution that
needs **I understand** ticked.

**What it needs.** zensmu with iGPU Curve Optimizer support, a GPU load tool and a
readable kernel log. Loads, in this order for **Automatic**: `vkmark` (Vulkan, only
when it can run without a window), `glmark2` (off-screen). `llama-bench` can be chosen as an AI-like load when it is on PATH and a
model file is set that fits in the free memory. A load that turns out to run on another
graphics card is stopped within seconds, or after half a minute when that card does not
report its work. **Install** adds a missing load tool from your distribution's packages and
**Download model** fetches a model file; both ask first. `corecycler doctor` lists the
load tools it found and the kernel-log source (`journalctl -k`, else `/dev/kmsg`); with
no load tool or no readable kernel log the mode is disabled.

**The search.**

- Starts at 0 (or the chosen start), steps by 2 (1-5) and stops at -15. **Allow below
  -15 (risky)** lowers that floor after a warning. Each
  value is soaked under GPU load (default 5 minutes). The best value is then confirmed
  under a mixed load (default 20 minutes): heavy bursts with idle gaps of 2-30 s,
  because load changes are where a marginal value fails.
- On a failure the search backs off 2 from the failed value (toward 0) and confirms
  there; a failed confirm backs off again. A failure at 0 ends the session: that is not
  an undervolt problem.
- A confirmed value is stored as an iGPU result (**Tuning results** in the Power & Clocks tab) with
  the iGPU clock cap in force while it was tested (the card maximum when automatic), so
  workload profiles know the clock it is proven at.

**Watching for trouble.** While a test runs, the kernel log is followed line by line
for amdgpu ring timeouts, GPU resets, page faults, `VM_L2_PROTECTION_FAULT`, MES and SMU
failures, failed ring tests and amdgpu `*ERROR*` lines, and the GPU temperature is read
from the card's hwmon. On the first kernel warning the load is stopped and the iGPU is
set to 0 at once, and the value counts as failed. A temperature at or over the limit
(default 95 °C) stops the test and pauses without blaming the value. A lost kernel-log
reader, or a load tool that quits with an error but no kernel warning, also pauses:
tuning never runs blind. After each passing test the kernel log since its start is
checked once more for late lines.

**The value is applied only during a test.** Every test end, failure, pause, stop,
error and exit sets the iGPU back to 0. Nothing is applied at boot. **Apply result**
sets the confirmed value only when you ask (it lasts until the next reboot).

**Crashes.** The value under test is written to the session state
(`~/.local/share/corecycler/igpu-tune.json`) before it is applied. If the machine
reboots, the desktop or app crashes, or the kernel survived a GPU reset, the next resume
counts that value as failed and backs off. With **Continue automatically after a
crash** on (recommended), the background service runs the search and resumes it after
a crash, with the same settle delay and automatic-resume limit as CPU tuning; three
crashes in a row pause the session. CPU and iGPU tuning never run at the same time.

**Status and resume.** The status area shows the proven value, the values that failed
and what happens next.

- **Resume testing** (`corecycler igpu-tune --resume`) continues the unfinished session
  from its last proven value until its confirm passes; it also works after a panic.
- **Resume from** sets where it continues, with the CPU rules: closer to 0 than the
  proven value is taken as known good and the search continues deeper from there; more
  negative is untested and is confirmed first (`--resume --resume-from N` in the CLI).
- **Restore last known good** sets the session's last proven value (0 when nothing is
  proven), never the value that was under test. It shows the value first and logs it.

CLI: `corecycler igpu-tune [--start N] [--step N] [--floor N] [--soak-min N]
[--confirm-min N] [--temp-limit C] [--load auto|vkmark|glmark2|llama-bench]`. A new
search keeps the earlier session file as `igpu-tune-<n>.json`.

## Emergency: Panic and Restore good

### Panic

The red **Panic** button at the right end of the tab bar (shown while a test or tuning runs, no confirmation) and
`corecycler panic` put everything back to stock:

1. A record of what was live is saved first, in
   `~/.local/share/corecycler/panic/panic-<date>-<time>.json` (never overwritten): the
   Curve Optimizer values, iGPU CO, Fmax, power limits, iGPU clock cap, CPU clock caps
   and the session's proven values.
2. Tuning stops: the session in this window is aborted; a background service session is
   stopped with `systemctl stop corecycler-tuner.service`. An iGPU test that the panic cut
   short counts as failed, so Resume testing backs off from it.
3. Every Curve Optimizer value and the iGPU CO go to 0.
4. CPU clock caps and the iGPU clock cap are restored.
5. The stored values that trust mode re-applies after sleep are cleared.

Fmax and power limits are only recorded, not changed. Each step runs even when another
fails, and the result dialog (or output) lists every step.

### Panic shortcut

`sudo corecycler panic --install-sudoers` (or, in a run as root, the
**Panic shortcut** box in the Power & Clocks tab, which explains the rule and asks first) adds
`/etc/sudoers.d/corecycler-panic`. It lets only your user run exactly the panic command
as root without a password; the file is checked with `visudo -c` before it is put in
place, and an existing file the app did not write is never replaced or removed. The
command then prints how to bind `sudo -n <command>` to a key in GNOME (Settings >
Keyboard > Custom Shortcuts). `--remove-sudoers` (or unticking) removes it.

If anyone but root can change the Python or the app's files (a virtualenv or source
checkout in your home), the rule is refused: any program could run as root through it. If an
earlier version added it, remove it with `--remove-sudoers`. With hardware access set up, bind
`corecycler panic` instead; it needs no `sudo`.

### Restore last known good

**Restore good** at the right end of the tab bar (on the testing tabs) and `corecycler restore-good` apply only proven values:
from the newest panic record, else the newest session's confirmed values and its tested
setup, never a value that was still under test. The recorded iGPU clock cap is applied
too, and Fmax and power limits only when they differ from the recorded ones. The proven
iGPU Curve Optimizer value is included when there is one: the iGPU tuning session's
proven value, else the newest stored iGPU result (see [iGPU tuning](#igpu-tuning)). A preview
is shown first and nothing changes until you confirm (`--yes` skips the question in the
CLI). It is refused while a tuning session runs.

## Raising a clock above the proven one

Tuned values are proven at the Fmax and iGPU clock they were tested at. Raising Fmax
(ZenSMU PBO apply, applying a zensmu profile or saving it for boot, applying a workload
profile that uses the active tuned result) or the iGPU clock cap above that clock (more
than 25 MHz) opens a warning:

- **Back off and re-test (recommended)**: moves the chosen cores (all by default) the
  chosen number of steps (default 5) toward 0, never past it, writes those values
  before the clock goes up, applies the higher clock, then starts a re-test of the
  backed-off values at the new clock. With **Search deeper again from there** it starts
  a normal tune from the backed-off values instead.
- **Apply anyway**: applies the higher clock and marks the tuned result *(unproven)* in
  the Tuning results list until it is re-tested.
- **Cancel**: changes nothing.

## Checking that an undervolt is applied

Curve Optimizer values can be written but not read back on this CPU, so the only proof that a write works is a change in behaviour. The check loads one core and alternates Curve Optimizer 0 and a test value (default -30, never deeper than the core's proven value). It compares package power and the core's effective clock. A working undervolt draws less power at the same clock, or clocks higher at the same power.

- In the app: Power & Clocks tab, Curve Optimizer section, "Check undervolt is applied". It takes about a minute and asks before it writes anything.
- Command line: `corecycler co-check [--core N] [--offset -N] [--seconds N] [--rounds N] [--all-core]`. Exit code 0 means applied, 2 not applied, 3 unclear, 1 error.
- It refuses while tuning runs, parks other cores with stored values at 0 during the test, and always restores the earlier values and stops the load.
- Verdict: applied when power is at least 3% lower at an unchanged clock, or the clock is at least 1.5% higher, and the change is more than twice the normal difference between rounds (the noise). Not applied when neither moves beyond noise. Otherwise unclear (for example a noisy machine or missing sensors).
- Sensors: the package energy counter (needs root) or ZenSMU telemetry for power; APERF through the msr module (or cpufreq) for the clock; the k10temp sensor for temperature.
- `--all-core` loads every core and writes the same offset to all of them (capped at -20); the expected signal is a higher all-core clock at the power limit.

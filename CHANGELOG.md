# Changelog

All notable changes to this CoreCycler-for-Linux project are recorded here,
following [Keep a Changelog](https://keepachangelog.com/) and
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added (all-core load test)

- **Stress Test → All cores at once** loads every physical core together with the chosen backend, for a set duration or
  until **Stop**. It stops at the CPU stop temperature and does not start without a temperature reading. An error cannot
  always be traced to one core, and the result says so. Per-core results, history and core limits are left as they are.

### Added (2026-12-29 updates)

- **Settings → Check for updates** asks GitHub for a newer ZenWatt. **Check automatically** does so at every start and
  once a day; it is off unless you switch it on, and installs nothing.
- **Update** installs a patch release (same first two numbers) in a copy set up with `install.sh`, checks that it
  starts, and goes back to the previous version if it does not. Larger releases, the .deb package and Nix get a link.
  A checkout with local changes, own commits or another branch is left as it is, with the reason.
- With an update, or on its own, a LACT or ZenSMU package that is older than the version ZenWatt was tested with is
  replaced by that version. Prime95 and the kernel drivers stay as they are; ZenWatt says so when their version differs.
- An update that is cut off, by a crash or a power cut, is noticed at the next start. ZenWatt names what happened and
  offers **Finish update** or **Go back**. Files that may be yours are never touched.
- The check that a new version starts now builds its real window, off-screen, without reading the hardware or your
  settings. A release that is not on the main branch, or was withdrawn, is refused.
- No test or tuning starts while an update or the LACT install is at work, and after an update the old program only
  offers **Quit ZenWatt**.
- The steps that need your password run a copy of the installer that only root can change, checked against the text it
  had when ZenWatt started, or against the release. Before, they ran the file in the ZenWatt folder.

### Changed (2026-12-29 uninstalling)

- The question before uninstalling says that fan and graphics card settings are not reset, and has
  buttons to the pages where they can be, for as far as there is something to set back.
- The message after uninstalling says first that ZenWatt is uninstalled and that nothing else is
  needed. What stays on the PC comes next, and how to remove that too is marked as optional.

### Added (2026-12-29 Read all)

- Power & Clocks: **Read all** reads every CPU figure ZenSMU offers after the administrator
  password: power limits, factory limits, boost, temperatures, clocks, voltages, Curve Optimizer
  per core and Curve Shaper. It changes nothing. A PC with hardware access already set up needs
  the update of its helper (version 9) first; the button there says **Update access**.

### Added (2026-12-29 CoolerControl and LACT inside ZenWatt)

- CoolerControl and LACT that ZenWatt installs no longer add icons to the app menu.
  `install.sh fans` installs only CoolerControl's service, and `install.sh card`
  hides LACT's menu entry for you. What was installed before stays as it is.
- Fans tab: **Install desktop app** adds CoolerControl's own app (`install.sh fans-app`).
  Without it, **Open CoolerControl** opens its page in the browser.
- Fans and Graphics card tabs: **Hide from app menu** and **Show in app menu**, also
  for a CoolerControl app or LACT you had already. A menu file you made yourself is never
  touched, and uninstalling ZenWatt shows the entries again.
- **Open CoolerControl** is now also there when CoolerControl finds no fans or
  has locked its settings.

### Fixed (2026-12-29 fan driver)

- `install.sh fan-driver` asked for an it87 version that does not exist, so
  the Gigabyte motherboard fan driver could not be installed.

Current version: 0.0.1. A per-core CPU stability tester and AMD PBO Curve
Optimizer tuner for Linux, packaged as a NixOS module with an overlay.

### Added (2026-12-26 Fans tab)

- Fans tab: speeds of the CPU and case fans, with a fixed speed or a
  temperature curve for each, through the CoolerControl service. Curves reach
  full speed at 90 °C. All fans automatic gives them back to the BIOS.
- `install.sh fans` installs CoolerControl. The full install offers it.
- The page shows a speed or curve as its own only when it is exactly that. Any
  other plan, such as one made in CoolerControl, is shown with its name and stays
  as it is until you choose something else.
- A curve follows the processor's own sensor first, and one whose sensor is
  missing says so instead of moving to another.
- When a plan is not accepted, the page says why and which fans were not tried.
  Change token replaces a wrong access token.
- If installing CoolerControl fails, `install.sh` takes back the package source it
  added and finishes the rest.

### Fixed (2026-12-27 locks of the Fans and Graphics card pages)

- One failed answer of CoolerControl or LACT no longer opens a locked page.
- The service is asked again right before a fan change, as it was for the card.
- A token that gets write access in CoolerControl unlocks the Fans page by itself.
- A locked page says when edits are not in force, and why a change was not applied.

### Added (2026-12-27 installer: LACT, and questions first)

- `install.sh card` installs LACT for the graphics card on Ubuntu 24.04, Ubuntu 26.04
  and Debian 13, after checking the download. It never replaces a LACT that is there.
- The full install asks before it adds CoolerControl or LACT, and adds neither
  without a keyboard. `install.sh uninstall` says how to remove LACT.
- It also asks before it starts a CoolerControl that is stopped, and says when
  settings an earlier LACT saved in `/etc/lact/config.yaml` are used again.
- Ctrl+C stops the whole install. Before, it could go on with the next step.

### Added (2026-12-27 what the services really do)

- The Fans and Graphics card pages say when CoolerControl or LACT is too old or
  newer than tested, and lock the settings of one that is too old.
- Fans: safe mode, a token that may only read, a start of the PC without the fan
  settings, a link with the power mode, and a controller, sensor or BIOS that
  keeps a fan from doing what is set.
- Graphics card: LACT's active profile, and a lock while LACT switches profiles by
  itself. The fan curve names the temperature it follows.
- Both pages say when a second program sets the same fan.
- The LACT tab is called Graphics card.

### Fixed (2026-12-27 curve functions)

- A curve whose function was changed in CoolerControl is shown as changed outside
  ZenWatt, and none is saved with another function than the default one.

### Fixed (2026-12-27 running install.sh again)

- After an upgrade of the system, ZenWatt's `.venv` is made again when it belongs to
  another Python. A link, or a folder with other files, is never cleared.
- A run that is stopped halfway leaves no half-written system file, and the next one
  finishes what an older version left. Files you changed yourself stay as they are,
  and the script says what that means.
- It says when an upgrade switched off CoolerControl's package source.
- Another program's driver that does not build no longer stops ryzen_smu.
- A CoolerControl signing key that was there already is not removed when the step fails.

### Fixed (2026-12-27 install guide)

- A full `install.sh` repeats at its end what to do before the restart, with the
  Secure Boot key first. It also installs `pkexec`, which hardware access needs, and
  `install.sh smu` and `install.sh fans` work on a system that knows no packages yet.
- The guide names what a run from source needs, and the graphics load for
  Ubuntu 24.04, whose vkmark cannot run without a window.

### Fixed (2026-12-26 older histories, and hardware access of another version)

- A history that an older version kept under `/root` is taken over again when ZenWatt
  runs with sudo, now with everything in it: also a session's limits, notes, edited
  start values and clock stretch references. Cut off halfway, nothing comes in twice.
  If it does not work, a note says why. A history that an earlier version already took
  over is still complete in its `.adopted` file.
- A first start that was cut off no longer leaves a history that cannot be used, and one
  that recent versions left like that is completed.
- Alerts and names set for a graphics card while its older settings could not be moved
  yet are kept.
- The hardware access window says which helper version is installed and what does not
  work with it. Where the background service refuses because of it, the message opens
  that window.
- **Use at boot** no longer sets an iGPU clock limit through hardware access of version 6
  or older: on a PC with a separate graphics card that limit could land on that card. It
  asks for the hardware access update first, which also corrects a limit set earlier.
- **Fans:** when Apply works for some fans only, the message names the ones already
  changed. A fan changed outside ZenWatt while you edit it here now says so.
- An older ZenWatt no longer offers to put its older helper over a newer one.

### Fixed (2026-12-26 iGPU tests and the LACT page with two graphics cards)

- An iGPU test load that turns out to run on another graphics card is stopped within
  seconds, or after half a minute when that card's driver does not report its work.
  ROCm and CUDA are not offered to it.
- iGPU tuning no longer opens a 4K window over the desktop when vkmark cannot run
  without one. It uses glmark2, or says what is missing.
- A model for llama-bench that does not fit in the free memory is refused.
- A crash or a graphics error before an iGPU value is set no longer counts against it.
- The LACT page says for each card whether it is a separate card or built into the
  processor, and its place in the PC.

### Fixed (2026-12-26 your last choice holds after sleep, and plainer texts)

- After Reset to stock, Reset to boot or Rollback, sleep no longer brings back the
  boot profile's core values or those from before a check that was cut off. On a
  processor whose values cannot be read, nothing is sent after sleep, as the page
  says. A choice that could not be saved (a full disk) is named.
- Rollback says that it goes back to before the last change made through ZenSMU, and
  that it can also replace core values set since then.
- After such a Rollback, changing one core no longer hides that the others may still
  hold untested values.
- Many warnings, tooltips and docs say the same in plainer words.

### Fixed (2026-12-26 two graphics cards, and a stop at a bad moment)

- History, alerts, charts and widget values of a graphics card stay with that card
  when the system numbers the cards differently, for example after changing the
  first display in the BIOS. What was recorded under a number moves to the card it
  was about. Two cards of the same name are shown with their place in the PC.
- Hardware access opens the clock files of the graphics inside the processor only.
  Those of a separate graphics card are closed again. Install update applies this.
- Stopping a command-line or background run no longer interrupts a write halfway:
  the run stops right after the step it is in, and sets the cores back.
- When ZenWatt is killed during an iGPU test and the iGPU cannot be set back to 0,
  a desktop message and the iGPU page say so.
- An iGPU value you apply, by hand, from a result, with a profile or with Restore
  last known good, can no longer be replaced by the clean-up of an earlier run.

### Fixed (2026-12-26 your latest core values win)

- After an undervolt check that was cut off, Reset to stock or Reset to boot on
  Power & Clocks is the last word: the values from before the check are not
  offered or sent again. This also holds on processors whose values cannot be
  read back, and for a reset made outside ZenWatt where it can be told apart.
- It stays that way after sleep, for the next check or tuning run, and with a
  full disk. After a Rollback, which can bring a tested value back, the bar is
  shown again.
- Reset to stock, Reset to boot and Rollback are refused while a tuning run or
  undervolt check holds the cores.
- A second check that is cut off, and a value the processor did not replace, are
  now on record too.
- Where every core was at 0 when the check was cut off, the bar also has
  **Keep 0**.
- The bar appears at once when a check could not put the values back, and a
  check that could change nothing leaves no record behind.
- Notes at the start: a closed note stays closed, power limits are reported once,
  and nothing is said about boot settings that are not installed or turned off.

### Fixed (2026-12-26 questions before something is lost)

- Choosing a shorter time under **Keep history for** asks before it deletes the
  older sensor history, and says how much goes. No keeps everything.
- **All fans automatic** asks first, and names the fans and the changes you have
  not applied.
- Test runs older than 90 days are no longer deleted at every start, which happened
  without a word. Everything stays until you delete it on the History tab. A
  `history_retention_days` you set to another number in `settings.json` still works.
- When the Monitor's settings file cannot be read, sensor history is kept for a year
  instead of being cut to 30 days.
- iGPU tuning does not start when the system cannot say for sure which graphics
  are the processor's own. Before, a separate card that was alone could be tested
  in their place on an old kernel.
- When the sensor history cannot be changed, for example because it is locked, a
  shorter time to keep it is not taken over, nothing is deleted and a message says why.
- On the LACT page nothing can be changed while LACT is still answering Keep or Revert.
- iGPU tuning sets the session's own clock again before each test, because a graphics
  reset puts it back to automatic. Before, a value could count as proven at a clock
  it was not tested at.
- When a tuning run could not set the iGPU back to 0, ZenWatt remembers it and does it
  at the next start.
- The install steps for Ubuntu and Debian start with installing git, and say when
  to restart and what the script does not install.
- A settings file that cannot be read, the logs of a failed mprime test and an adopted
  root history are set aside under a new name. Before, an older copy was replaced.
- **Stop at boot** switches off the iGPU clock, the CPU clock limits and the Curve
  Optimizer values also when ZenSMU was removed or one part fails. It then checks what
  is still set at boot and names it. Before, the first failure left the rest on.
- **Stop at boot** keeps the crash guard until the boot services are really gone. Before, a
  cancelled password left them on without the guard, so Curve Optimizer values that had
  crashed the PC could be set again at the next boot.
- **Stop at boot** says when a password was cancelled at the ZenSMU step, no longer says the
  rest is off when that could not be checked, and switches off ZenSMU's enforce service
  also when the other one fails.
- The Power & Clocks page shows what ZenWatt sets at boot also when ZenSMU was removed.
- **Continue automatically after a crash** can test again: the background service gets its
  own place to lock a test to one core. Before, it depended on a desktop login it does not
  have. Update hardware access first; the service itself is then updated the next time
  you turn it on or start tuning with it.
- Logging out ends ZenWatt also when it is kept in the top bar, after it stopped its tests
  and put their values back. A stress test ended that way is listed as stopped, not crashed.
- Closing the window no longer lifts the clock limit of a tuning run in the background service.
- The bar that names untested values still set after a crash also shows with history turned off.
- **All fans automatic** leaves a fan alone that disappeared and came back while it asked.
- When LACT itself stops while a card is read, the page says so instead of naming the card.
- Core tests of a few seconds pass only when the test was seen on its core. Before, one that
  ended before the first check could pass without it.
- iGPU tuning on graphics that also draw the desktop: a clear warning, and when ZenWatt is
  killed during a test, a small helper sets the iGPU back to 0 at once.
- The timed re-check of the iGPU clock is paused during iGPU tuning, and after Panic until
  the next Apply. Before, it could change the clock in the middle of a test.
- With two AMD graphics, a kernel error that names no card pauses iGPU tuning instead of
  counting against the iGPU, unless a later line names it.
- Apply result and Restore last known good on the iGPU page wait for a tuner that runs elsewhere.
- What ZenWatt found or put right at start is said in a bar over the pages: a stress test that
  was cut off, clock limits or loads left by a crash, an iGPU value set back to 0, boot
  values that were skipped after a crash, and a paused iGPU clock re-check.
- Values left by an undervolt check that was killed can be put back, like those of a tuning.
- The iGPU Tuning page shows which value the background service is testing.
- History opens also when the last minute could not be saved, and says so.

### Documentation (2026-12-26 what is set, and when)

- The README says what writes Curve Optimizer values, what sets values again after a
  reboot and how to stop that, and that a stress test can lift clock limits for the run.
- The installation page says what still needs root or a password, that zenpower has no
  voltage on Zen 5, and that Curve Optimizer needs Zen 3 or newer.

### Fixed (2026-12-26 your own power limits are never overwritten)

- After a tuning session, Fmax and power limits are only put back when ZenWatt
  can read that the session's own values are still set. Before, a value that
  could not be read counted as unchanged, so older and higher limits could
  replace your own. The same could happen after sleep, or after a session that
  set only Fmax.
- When only a part of a session's limits could be set again after a restart or
  sleep, that part is taken back, and the message says so.
- Limits a stopped session left are shown in the bar over the pages, with
  **Put back**. The Auto-Tuner page says what became of a session's limits.
- Session limits up to 100 W no longer ask for the administrator password, as
  documented. Limits above 100 W still do.
- Limit boxes you did not change are left out of the session. Before, the value
  they showed could be old, and was set again.
- Resume asks before it raises limits that are lower now than when the session
  started. The background service and the command line never raise them by
  themselves, also not after a restart or sleep: the session waits and says why.
  Limits you set for the session itself are set again after a restart or sleep,
  but not when you lowered them during a pause.
- Dry Run cannot be switched while the Auto-Tuner runs, and a dry run leaves the
  record of a crashed run alone.
- Panic says when stopping the session put the earlier limits back, instead of
  always saying that they were left as they are.
- Restore last known good sets values that were proven under a session's own
  limits only until the PC sleeps, because sleep resets those limits.
- With **Trust CO writes** and timed re-apply on, and the file of written values
  missing (a full disk), the first re-apply after a sleep could leave or send a
  crashed run's untested core value and forget the earlier one. It now puts the
  earlier value back, and keeps the record until that has worked.
- When the card chosen on the LACT page disappears, such as during a graphics
  reset, changes you had not applied are dropped and the page says so. Before, the
  page moved to another card and Apply sent them there.
- Switching the theme could crash ZenWatt when a closed window was cleaned up at
  that moment.
- The power split and iGPU tuning say which graphics they mean, and the desktop
  widget tells two graphics cards apart.
- When you change one power box, the other two take the limits in force when you
  press Start, not the ones from when the page opened.
- Closing the window or Panic during iGPU tuning no longer waits for a password.
- The iGPU clock limit, also at startup, never goes to a separate graphics card
  when the clock of the processor's own graphics cannot be set. iGPU tuning then
  still watches the temperature.
- iGPU tuning no longer passes a value when it cannot see the load working on the
  processor's own graphics, also on a PC with one card. A failure of another card
  no longer counts against the iGPU.

### Fixed (2026-12-26 after a crash and after sleep)

- When ZenWatt closed unexpectedly during CPU tuning, it now says at the next
  start which core values are still set. **Put back** sets the values from before
  the tuning again. Nothing is changed without that button, and it is not offered
  after a restart, after a sleep that reset the values, or for a core you changed.
- Not every kind of sleep resets core values. After a crash and a sleep, ZenWatt
  therefore writes the earlier values, 0 included, and higher limits are not
  offered while a tested core value may still be set.
- The timed re-apply, a new session that starts from the current values, and a
  full disk can no longer bring back a value from a tuning run that crashed.
- Values you apply on the Curve Optimizer tab, or restore with Restore last known
  good, count as your own. A dry run no longer clears the notice about values a
  crashed run left.
- After Panic no earlier core values come back when the PC sleeps.
- Waking from sleep keeps the CPU clock limit and Curve Optimizer values you
  applied last, where the startup profile used to replace them. Values from a
  tuning run that crashed, or proven under a session's own limits, are not set again.
- A Curve Optimizer value that could not be confirmed is put back when you stop.
- When a tuning run does not start, other runs are no longer blocked until
  ZenWatt closes.
- Use at boot no longer promises the OS power mode, and says that Cores and the
  OS power mode are only set by Apply.
- Values set before the PC slept are marked as maybe reset. Curve Shaper and the
  manual iGPU Curve Optimizer say that sleep and a restart reset them.

### Fixed (2026-12-26 iGPU tuning tests the right card)

- On a PC with a separate graphics card, the iGPU test load now runs on the
  processor's own graphics. Before, it could run on the separate card, so iGPU
  values could pass without being tested. Repeat iGPU tuning done on such a PC.
- During the test ZenWatt checks that the load keeps the iGPU busy. If it does
  not, the test stops and the value gets no result.
- Errors of the separate card no longer fail an iGPU value.
- Clear limits in a profile also removes limits of cores this PC does not have.

### Fixed (2026-12-26 nothing stays set without saying so)

- Uninstalling, or removing hardware access, now says what stays set. If ZenSMU
  still applies its saved profile at every start, it gives the command that
  stops that. ZenSMU and LACT themselves are left alone.
- Stopping the Auto-Tuner puts Fmax and the power limits back to what they were
  before the session, and so does the end of an iGPU tuning run. After a crash
  the iGPU limits go back when ZenWatt starts. A finished Auto-Tuner session
  keeps its limits, because its values were proven with them, and says so.
- Resuming a session sets its limits again before the next test.
- Limits you changed yourself during a session are left as they are.
- The LACT page says that kept settings also return after sleep and a restart,
  without ZenWatt.
- Texts about Curve Optimizer and iGPU clock values say that sleep resets them too.

### Fixed (2026-12-26 a good core or value no longer fails for something else)

- Errors that the PC logs while waking up no longer fail the core under test. The
  run ends without a verdict.
- A graphics reset from one iGPU test no longer fails the next value. ZenWatt
  waits until the reset is over, and pauses if the errors go on.
- A stress load left over at the end of a test is now really stopped.
- The variable load test no longer starts a tool for its last few seconds.
- A finished session stays finished when its setup cannot be saved.

### Fixed (2026-12-26 a core that was not fully tested no longer passes)

- An error that a stress tool prints only when it is stopped now fails the core.
  So does a hardware error in the last seconds of a test.
- A core whose test is stopped in the variable load or idle part has no result.
  Before, it was recorded as passed. A stopped memory test no longer says PASS.
- A stress tool that quits early, or whose results cannot be read, counts as not
  tested.
- When the PC sleeps during a test, the run ends without a verdict, because sleep
  resets the Curve Optimizer and power values. The Auto-Tuner puts its values
  back and pauses.
- When the disk is full, stopping still puts the Curve Optimizer values back, and
  ZenWatt says what could not be saved instead of closing.
- Loads left behind by a ZenWatt that crashed are stopped at the next start, and
  closing the window stops every test it started.
- A stopped test keeps its passed and failed counts in the history.
- Package watts stay right when the energy counter starts again.
- The stop temperature works with the zenpower5 driver.

### Fixed (2026-12-26 the right core, card and module)

- Core clock limits use the processor's own core numbers, as Curve Optimizer and
  the test results do. On processors whose numbers have gaps, such as 0-5 and
  8-13, limits filled in from a tuning result went to the wrong cores. If you
  saved core clock limits on such a processor, check them again.
- Limits for cores that are off wait until those cores are back.
- Core power stays with its core when another core is off.
- With an AMD graphics card next to AMD built-in graphics, the iGPU clock limit
  and the power split always use the built-in graphics. For the limit at boot,
  choose Install update under hardware access.
- A memory module that stops giving its temperature shows "--" and no longer
  takes the next module's place.
- A peak current that cannot be read, and a chart without readings, show "--"
  instead of 0.
- The Curve Optimizer page no longer says it is connected when the driver gave no
  values, and says so when it may not write.

### Documentation (2026-12-26)

- Links and commands point at ZenWatt, tab and button names match the app, and the
  hardware access table says what each setup allows.

### Security (2026-12-26)

- `install.sh smu` downloads and builds the ryzen_smu driver in a folder only
  root can change.
- When ZenWatt runs as root for a user, it opens and creates that user's logs,
  database, settings, profiles, exports and test files with the user's own
  rights, and keeps its icons in a private folder.
- The panic shortcut that needs no password is refused when anyone but root can
  change what it runs. If an earlier version added it, remove it with
  `sudo corecycler panic --remove-sudoers`. Run as root, ZenWatt points it out.
- Set up hardware access installs only the helper whose checksum was shown, and
  says when that file is not protected, also on the command line.
- Folders, lock files and history files that ZenWatt makes for a user while it
  runs as root are made with that user's own rights too.

### Fixed (2026-12-26 removal and boot settings)

- Remove setup and `install.sh uninstall` also remove the boot services, which
  used to stay behind and fail or keep running.
- A hardware access setup that cannot finish changes nothing, and one that
  stopped halfway is no longer shown as ready.
- When Use at boot is cancelled or fails partway, the earlier boot settings are
  put back.
- Per-core Curve Optimizer values are not applied at boot without their crash
  guard. Choose Use at boot again if the log says so.
- Removing works with the first helper versions, and when ZenWatt's own Python
  no longer runs.
- `install.sh` repairs an app install that was cut short, and says when
  `RYZEN_SMU_REF` was not used.

### Fixed (2026-12-26 a driver, service or tool that goes away)

- A stress tool that is missing or not allowed to run no longer marks every core
  as failed. The test stops, says why, and those cores count as not tested. The
  memory test says "could not run" instead of FAIL.
- Curve Optimizer notices when the ryzen_smu driver is unloaded or comes back,
  names cores that could not be reset, and never calls an empty backup complete.
  A failed backup no longer replaces an earlier good one.
- Without membership of group zenwatt, reading Curve Optimizer values no longer
  asks for the administrator password again and again.
- Memory clocks and the CPU voltage no longer stay on an old value when their
  driver goes away. A reloaded sensor chip is found again, and one unreadable
  chip no longer stops ZenWatt from starting.
- When LACT stops before a change is confirmed, its tab says so and no longer
  claims that the old settings are back.
- The tuner log gives the real reason when a Curve Optimizer write fails.

### Added (2026-12-25 one-command install on Ubuntu and Debian)

- `install.sh` installs the system packages, the ryzen_smu driver and ZenWatt,
  with an app menu entry and a `zenwatt` command that need no `sudo`.
- Launching ZenWatt while it runs in the top bar opens its window again.
- LACT tab: live GPU values, power limit, voltage and clock offsets and fan
  control through the LACT service. Settings it does not show stay as they are,
  and LACT reverts a change that is not confirmed. Without LACT the tab says so.

### Added (2026-12-26 zoom)

- Hold Ctrl and scroll to make the whole app larger or smaller, 70% to 200%.
  Ctrl with plus, minus or 0 does the same, as does Settings > Zoom. The level
  is remembered.

### Fixed (2026-12-26 per-core tests stopping after a few seconds on Ubuntu)

- Ubuntu and Debian ignore the core lock for a normal user, so every per-core
  test ended in a containment fault. `install.sh cores` turns the lock on, and
  is part of the full install. Restart the PC once afterwards.
- ZenWatt checks that the lock really holds before a test starts. If it does
  not, the test is refused with a message that says how to fix it.

### Fixed (2026-12-26 no CPU package power on desktop Ryzen)

- Monitor shows the CPU's package power and its limit under the CPU, read from
  ryzen_smu. No password or extra access is needed. Before, only the
  integrated graphics' own power was listed.

### Changed (2026-12-25 only Stock ships as a profile)

- The six preset profiles and the two auto-switch rules are gone: their limits
  were made for one processor. A new install has the built-in Stock only;
  profiles that already exist are left alone.
- The core list on the left can be made wider by dragging its edge; its text
  grows with it and the width is remembered. Double-click resets it.
- The animated background keeps moving while another app is in use. It still
  stops during tests and while the window is minimised or closed to the tray.

### Fixed (2026-12-25 text cut off)

- Monitor: the device names in the sidebar, long chart titles and the toolbar
  buttons are shown whole at every window size, and sensor names keep their room.
- Pop-ups grow with their text, and message boxes fit their title.
- Table columns are never narrower than their heading, and the main tabs tighten
  before one scrolls out of view.

### Fixed (2026-12-25 missing title bar buttons on GNOME Wayland)

- ZenWatt prefers XWayland when it is available, so the window has minimise and
  close buttons and the desktop widget can stay on top.
- The app always opens on Monitor's All sensors page, also after tabs were
  reordered.

### Fixed (2026-09-23 Cezanne CO read-back sends the bare slot, issue #18)

- With its cores mapped, the 5600GE then failed every CO write on read-back
  ("wrote 1, read back 0" on all six cores). Cezanne's RSMU `0xC3` read takes
  the bare physical slot, the argument ZenStates-Core's
  `GetPsmMarginSingleCore` sends on its APU SMU types and ryzen_monitor_ng
  sends on Cezanne; CoreCycler sent the packed CCD/slot word the set command
  takes, which differs from the bare slot for every slot but 0, and slot 0 is
  fused off on this part. The read now sends the slot the set addressed, and refuses a core
  whose address carries CCD or CCX bits a bare slot cannot express. Every
  other generation sends the same read as before.

### Fixed (2026-09-23 per-core CO on harvested Cezanne APUs, issue #18)

- A six-core Cezanne (5600GE) numbers its cores 0-5, which cannot say which two
  of the die's eight slots are fused off, and Cezanne had no verified fuse
  address, so per-core CO refused. Its map is now read from bits 18:11 of SMN
  `0x5D448` (ryzen_monitor_ng); the desktop family address `0x30081D98` reads
  `0xFFFFFFFF` on this die. The reporter's dump confirmed it: the register
  fused off slots 0 and 1, the same two slots whose PM table core rows read all
  zero, so cores 0-5 now address slots 2-7. Every other generation reads the
  same address and bits as before.

### Fixed (2026-09-20 validation stage 6 sized its memory stressors against the whole machine, issue #17)

- Stage 6 launched one stressapptest per core with no `-M`, so every instance
  sized itself against all free memory and the kernel's OOM killer ended the
  stage on any machine (a 5700X3D with 32 GB lost all eight). The engine now
  reads one budget live at launch, `MemAvailable` capped by what is left under
  any `memory.max` or `memory.high` over the cgroup the stressors run in (read
  from the containment probe's own scope, since the lanes and the app sit in
  different slices) minus the larger of 1 GB and a tenth kept for the OS and
  the app, splits it equally, and hands each instance its share as `-M`; the
  numbers (total, available, cgroup limit and where it came from, headroom,
  per-instance size, instance count) are logged before the stage starts. A
  share below the 256 MB per-instance coverage floor skips the stage with the
  numbers, the way a missing tool already did, never as a verdict; a 200 MB box
  no longer "passes" a stage that loaded nothing. Each instance also runs as
  many copy threads as its lane has CPUs instead of one per CPU in the
  machine. The Memory tab's single-instance run is sized by the same budget;
  its private 75 percent rule and 1 GB fallback are gone.
- stressapptest's own allocation refusal (`freepages < neededpages`, `not
  enough pages for IO`, `failed to allocate memory`, `No memory found to
  test`) is now an environment fault that pauses with the cause, never a
  memory-error verdict; the supervisor consults the backend's parse even for
  an exit inside the startup window, which used to replace every such message
  with a generic one. An external kill during stage 6 names the budget that
  was attempted.
- The real-world soak logged and reported itself as stage 6 while running as
  stage 7, so the GUI showed "S6" twice; it now reports the cursor's stage.

### Changed (2026-08-18 the app renders in the desktop's own colors)

- CoreCycler no longer paints its own chrome. The 250-line hardcoded dark
  stylesheet is gone and every widget -- buttons, tabs, tables, scrollbars, and
  the save/load dialog -- is drawn by the desktop, so a KDE session gets a
  Breeze app and a GNOME session an Adwaita one. `gui/style.py` keeps only the
  colors that carry meaning the desktop cannot supply (the core-grid legend,
  status and phase colors, chart series) and resolves them against the current
  color scheme, with panels, borders and dimmed text taken from the live
  palette. A desktop that changes its scheme while the app runs is followed.
  The six arrow SVGs the stylesheet needed are deleted with it.
- Every color the app still chooses is gated on readability: state cells,
  status and phase text carry 4.5:1 against their own background in both
  schemes, dimmed text and chart series 3:1. Three colors that shipped below
  that in the dark theme (failed cells, mem-stress cells, the deeper hardening
  phase) were corrected.

### Fixed (2026-08-18 a sudo run keeps its own runtime directory)

- Qt reported the runtime directory on every lookup, first as one root does not
  own (it was the invoking user's, set so Qt could find the Wayland socket) and
  then, once that was dropped, as one that is not set at all. Root now gets a
  runtime directory of its own, made fresh per run as the base directory spec
  requires, which is possible because the Wayland socket is named by its
  absolute path and no longer resolved against it. The stress work root is
  unchanged: it follows the invoking user, never whoever the euid happens to be.

### Fixed (2026-08-18 a sudo run took root's own KDE colors, issue #14)

- A sudo run rendered light on a dark desktop even with the session's config
  search path recovered. KConfig reads `XDG_CONFIG_HOME` before that path, so a
  `kdeglobals` any earlier root run of a Qt or KDE app left in `/root/.config`
  decided the color scheme, and because KConfig merges per key the result was a
  half-and-half palette: root's window and view colors over the user's
  everything else. A sudo run now gets an empty config home of its own, fresh
  per run, so the recovered session is what decides and one invoking user's
  leftovers never reach the next. Nothing is written into the user's config,
  which was the reason the config home stayed root's in the first place.

### Fixed (2026-08-18 the save/load dialog was unreadable, issue #14)

- The dialog was the desktop's own all along; what was wrong was the app
  painting a dark stylesheet over it while the palette stayed the desktop's, so
  alternating rows, selection and icons kept colors that could not be read
  against the forced ones. It needed neither KDE nor sudo to reproduce: with no
  platform theme at all Qt's default palette is light, and the app's forced
  `#ddd` text landed on a `#f7f7f7` row. Fixed by the change above. The
  2026-08-18 identity recovery released earlier the same day did not fix it --
  it addressed the desktop handshake, which was not what was broken.
- Under `sudo` the desktop's appearance is now recovered read-only: the
  invoking user's config search path (their `kdedefaults` and config home)
  joins root's, so their color scheme and icon theme are read, while
  `XDG_CONFIG_HOME` stays root's own, so nothing is written into their config.
  Without it a root run renders in the toolkit's default light theme however
  the user's desktop is set.

### Fixed (2026-08-12 the GUI survives close, stop and refused starts mid-test)

- Closing the window while a test ran crashed every time: the history database
  closed first, then Qt delivered the worker's still-queued `finished` signal
  into the dead connection (`sqlite3.ProgrammingError`, three times on
  2026-08-11). The close path now disconnects the handler before stopping the
  worker, late handlers return early once the window is closing, a worker
  thread that crashes surfaces on the status bar instead of dying silently,
  and the results summary counts only cores that earned a verdict -- a stopped
  run no longer reads as failed silicon.
- Stopping a memory-stress run could hang the app: `stop()` and the worker's
  own `communicate()` waited on the same child and contended the waitpid lock,
  so a tool that ignored SIGTERM was never escalated to SIGKILL. `stop()` now
  only signals the process group and the worker stays the one reaper.
- A stress work directory that cannot be created (a read-only parent, found
  live on ryzen) is reported as "Work directory unavailable" with the real
  error and no worker starts, instead of an uncaught `PermissionError` out of
  the Start button.

### Changed (2026-08-11 stress runs inside a kernel-enforced cgroup boundary)

- Every stress process launches inside a transient systemd scope with
  `AllowedCPUs` pinned to the core under test, its lifetime bound to the app
  via `setpriv --pdeathsig`. A cgroup cpuset is a boundary the payload cannot
  widen with `sched_setaffinity`, replacing the 2-second re-pin chase that let
  mprime run its load on core 0 under the tested core's name (the all-32-CPU
  escape reproduced live on 2026-08-11). `systemd-run` and `setpriv` are now
  required tools in `corecycler doctor`; `taskset` is no longer used. When no
  cgroup mechanism exists the launch is refused, never run uncontained, and
  mprime refuses to start against a missing or unreadable config instead of
  falling back to one self-pinned worker per core.
- The escape watchdog judges the kernel's own record -- each scope's
  `cpuset.cpus.effective`, not the `/proc` affinity mask, which shows every
  CPU for a cpuset-confined process and could both false-pass and false-fault.
  A scope that vanishes, never adopts the payload, or runs wider than its lane
  fails as a containment fault, never as a core verdict.
- Every stress path (solo cycling, variable load, rapid transitions, parallel
  lanes, memory stress) runs through one supervised execution loop. Solo
  cycling records a failed core's verdict and moves on instead of stopping the
  whole run, an interrupted lane never invents a pass verdict, and a machine
  check without core attribution stops the batch as unattributed instead of
  blaming the tested core. Ring B gains live containment drift tests, and
  `scripts/live_scenarios.py` drives the real GUI, workers, scopes and
  database through scripted scenarios on real hardware.

### Fixed (2026-08-11 mprime writes real options; per-user work root)

- The instruction-set selector wrote a `TortureWeak` key that is not an mprime
  option -- requesting SSE ran AVX-512 -- and forced every CpuSupports flag
  with a misspelled `CpuSupportsAVX512`. The backend now writes the real
  `CpuSupports*` overrides, verified live on 31.04b02 (SSE -> Pentium4 type-1
  FFT, AVX -> AVX, AVX2 -> FMA3, AVX512 -> AVX-512), plus
  `EnableSetAffinity=0`, which removes mprime's self-pinning at the source. A
  version contract pins the verified set, with a Ring B drift test that fails
  on an unverified mprime version.
- `Threads=1|2` is honored as written: the scheduler no longer overwrites it
  with the SMT width, so one thread means one logical CPU and two mean both
  siblings; the tuner keeps full-core stress by requesting two explicitly.
- The default work root moves from the shared `/tmp/corecycler` -- where one
  sudo run's root-owned leftovers broke every later plain run -- to a per-user
  `XDG_RUNTIME_DIR/corecycler/work` with a user-cache fallback; sudo ownership
  is repaired on creation and the old default in saved settings migrates
  automatically. A `settings.json` without a `profiles` key is no longer
  misread as corrupt, which had silently moved the user's settings aside and
  reset them.

### Fixed (2026-08-11 a stopped tuner session is never lost, only stopped)

- A session that stopped early became invisible. `list_resumable_tuner_sessions`
  returns only `running`, `paused` and `validating`, so a **quarantined**
  session (the circuit breaker, after N crash-resumes with no surviving test
  between) or an **aborted** one dropped out of the picker entirely -- while
  every core's phase, baseline, best and confirmed offsets sat intact in the
  database. Issue #13: days of tuning apparently gone, and the only way
  forward was to start from zero.
- The picker now lists every recoverable session, newest first, with when it
  started, when it was last touched, its status and how many cores it had
  confirmed. Automatic resume is unchanged and still refuses a quarantined
  session: it is offered, never taken silently, and picking one asks first.
- Re-opening a quarantined session re-engages on proven ground only. Every
  offset that would reach the hardware -- the search position and the baseline
  every other core is restored to -- drops to the most aggressive value that
  session has actually SURVIVED, stock when it has survived none. Fail bounds,
  best offsets and phases are kept, so the work is continued rather than
  discarded, and the crash streak restarts.

### Fixed (2026-08-11 a backend is found where it actually is, on every distro)

- `sudo` replaces PATH with the sudoers `secure_path` on Debian, Ubuntu, Mint,
  Fedora and Arch, so a directory the user added to PATH in their shell is gone
  inside `sudo corecycler` -- and mprime and y-cruncher ship as tarballs that
  are never on PATH to begin with. Issue #12 reported exactly that: y-cruncher
  on PATH, "not installed or not on PATH" in the dialog. Tool lookup is now one
  resolver (`config.tools`) shared by every backend, taskset, dmesg,
  journalctl, dmidecode and notify-send, resolving `CORECYCLER_<TOOL>_BIN`,
  then the path recorded in `~/.config/corecycler/tool-paths.json`, then PATH --
  and an explicit path that is not executable is refused with the reason instead
  of silently falling back.
- A missing backend is no longer a dead end: CoreCycler looks for an extracted
  mprime or y-cruncher in the invoking user's `~`, `~/Downloads`, `/opt`,
  `/usr/local`, `/usr/local/lib` and `/usr/lib`, and offers what it finds. It
  never runs a scanned binary until the user picks it -- it runs as root, and
  silently executing something found in `$HOME` is what `secure_path` exists to
  prevent. The choice is recorded, so later runs resolve it without asking.
- New `corecycler doctor`: every external tool, where it resolved from, and any
  candidate found but not yet chosen. It replaces four different lookup paths
  (a `which` subprocess, two `shutil.which` call sites, and bare-name exec) --
  `which` is not even guaranteed present, being an update-alternatives symlink
  on Debian-family systems and absent from minimal Fedora images.
- New `distro-matrix` workflow: installs what `docs/installation.md` prescribes
  inside debian:trixie, ubuntu:24.04, fedora:latest and archlinux:latest, then
  asserts every tool resolves and that a y-cruncher tarball in `$HOME` is still
  discovered with PATH scrubbed to `secure_path`. Discovery is a pinned drift
  contract (`external-tool-discovery`) with a live Ring B test.
- Corrected in the docs, each verified against the distro's own package index:
  stressapptest is AUR-only on Arch (the documented `pacman -S` line failed),
  it IS in Fedora's repos (no source build), and y-cruncher is packaged both in
  nixpkgs and in the AUR. `packages.full` now bundles y-cruncher alongside
  mprime.

### Fixed (2026-08-07 core-slot discovery reads the fuse, not the CO mailbox)

- The slot discovery added for issue #11 rested on a premise the reporting
  5600X then falsified: it assumed a fused-off slot does not answer the CO
  read, and all eight slots of that six-core CCD answered. The probe never had
  any discriminating power, so a renumbered part could not be resolved at all
  and per-core CO stayed disabled. It is replaced by the SMU's own record --
  the per-CCD SMN **core-disable fuse** (CCD n at `core_fuse_addr + (n << 25)`,
  low 8 bits, a set bit being a fused-off slot), the same ground truth
  ZenStates-Core and ryzen_monitor read. Discovery now sends no CO traffic at
  all, and the falsified premise is pinned as its own live contract so a die
  that ever did discriminate would say so instead of being assumed.
- Fuse addresses are declared per generation and only where grounded
  (`0x30081D98` Vermeer/Warhol/Chagall/Storm Peak, `0x30081CD0` Raphael/Dragon
  Range, `0x304A03DC` Granite Ridge). The APU dies and Shimada Peak carry none
  — upstream excludes the former from the fuse path and marks the latter
  uncertain — so a renumbered part there refuses by name rather than reading a
  neighbouring generation's address and mapping cores from garbage.
- Reading an SMN register is a *write* of its address, and `ryzen_smu` ships
  `smn` root-only, so the NixOS module now grants it to the `corecycler` group
  alongside the mailbox files and the driver names that exact gap when it is
  missing. The non-NixOS recipe in installation.md is corrected with it: the
  old udev rule chmod-ed 0660 without ever changing the group, which granted a
  normal user nothing, and raced the driver's own sysfs creation.

### Fixed (2026-08-06 APU PBO commands, slot-proof soundness, wiring matrix)

- APU PBO command ids were desktop-copied like the CO ids before them; they
  now carry the reference APU RSMU block (ZenStates-Core APUSettings1, ids
  corroborated by RyzenAdj's RSMU paths): `set_ppt` maps to the APU
  SetSlowLimit — the sustained package-power analogue, since no desktop PPT
  command exists on APUs — tdc/edc to TDC/EDC-VDD, htc to SetTctlMax, scalar
  get/set to 0xF and 0x3F (Cezanne) / 0x3E (Phoenix and later), boost get
  0x42 everywhere with set-all 0x47 from Phoenix on, OC mode 0x17/0x18/0x82,
  and PM-table transfer/base/version 0x65/0x66/0x6. Rembrandt's CO range is
  pinned back to its documented -30..+30. All of it is a drift contract.
- `get_fastest_core_cmd` is removed from Zen 4/5 desktop sets: RSMU 0x59
  there is SetTctlMax — the thermal-limit SETTER — and the fastest-core query
  exists only on Zen 2/3 (still wired there). The latent misfire (a
  thermal-limit write masquerading as a read in system-state detection) can
  no longer be sent, and the absence is a pinned contract.
- The core-map gap proof is now per-CCD: only a hole internal to a group's
  own 8-slot window proves physical numbering, so a firmware that compacts
  ids per CCD while keeping the window stride (a multi-CCD sibling of the
  issue-#11 class) probes instead of silently cross-pairing cores. Holes are
  only trusted when every present CPU is online — a fully-offlined core fakes
  a hole — and while discovery runs the driver refuses rather than falling
  back to legacy addressing. `validate_profile` now refuses on an unusable
  core map exactly like start/resume, dry-run reset-all refuses like the real
  path, and the CLI no-SMU message no longer blames a missing module when the
  core map was the refusal.
- New emulated verification layers: a wiring conformance matrix drives every
  generation's command set through the real driver against a recording
  mailbox (exact mailbox, command id and encoded argument per operation, and
  zero traffic where a command is absent), and an end-to-end emulated tuner
  run on the renumbered-5600X shape proves engine traffic lands only on the
  discovered slots.

### Fixed (2026-08-05 core-id renumbering on harvested parts, issue #11)

- Some BIOS/AGESA builds renumber `/proc/cpuinfo` core ids contiguously on
  harvested parts (reported on a 5600X) instead of leaving holes at the
  fused-off slots; the SMU layer assumed core id == physical slot, so CO
  reads/writes addressed dead or wrong slots and failed. `RyzenSMU.set_topology`
  now discovers the id-to-(CCD, slot) map: numberings that prove themselves
  physical (holes, or only full 8-core CCDs) are used directly with no SMU
  traffic; an ambiguous CCD is probed once with the read-only CO query and its
  cores map onto the answering slots in ascending order (the order-preserving
  mapping Windows tools build from the root-only SMN core-disable fuse); an
  undiscoverable map disables per-core CO with an explicit reason surfaced in
  the GUI, on CLI stderr, and as a tuner start/resume refusal — never a write
  to the wrong core. Discovery is gated per generation by a declared
  `uniform_8core_ccds` command-set field, so heterogeneous Zen 4c/5c dies
  (Phoenix2, Strix Point, Krackan) and Strix Halo (classic CCDs, CO tuning
  unverified there) keep the previous addressing bit-for-bit.
- Reading "all cores" (backup, context capture, system state) now iterates the
  machine's real core-id set instead of `range(n)` — on gap-preserving
  multi-CCD parts (5900X-class, ids 0-5 and 8-13) it previously queried two
  dead slots and missed the two highest cores. `set_all_co` read-back now
  verifies against the first existing core instead of literal core 0, which
  can be a fused-off slot.
- Generation routing is now one declarative model table grounded in the
  pinned ryzen_smu driver's CPUID map, AMD's 16-model-per-die block scheme,
  and InstLatx64 dumps: Chagall (0x00-0x0F) and Rembrandt (0x40-0x4F) get
  their own identities, Storm Peak covers its whole 0x10-0x1F block, Shimada
  Peak routes by model (family 0x1A, 0x00-0x0F, dump B00F81) as well as by
  name, Strix Halo resolves to its own generation, and the heterogeneous
  Zen4c/5c dies (Phoenix2 0x78, Hawk Point 2 0x7C, Krackan Point 0x60/0x68)
  route to APU generations that never engage the 8-slot core map. Unmatched
  family 0x19/0x1A models now fail closed to UNKNOWN instead of inheriting a
  desktop generation (Zen 6 CPUID sightings already sit outside every block).
- APU Curve Optimizer command IDs were desktop-copied and wrong; they now
  match the reference implementations (ZenStates-Core APUSettings, RyzenAdj):
  Cezanne sets via MP1 0x54/0x55 and reads back via RSMU 0xC3; Rembrandt,
  Phoenix, Phoenix2 and Hawk Point set via MP1 0x4B/0x4C with RSMU gets 0x2F
  and 0xE1; the Strix/Krackan class shares 0x4B/0x4C with RSMU get 0xAF. CO
  reads now ride the get-side mailbox where it differs from the set side, and
  the APU command IDs are pinned as a drift contract.

### Fixed (2026-07-20 packaging)

- The wheel installed ten flat top-level entries (`main`, `cli`, `notify` and
  the seven package directories) straight into `site-packages` — a global
  namespace. hermes-agent ships a flat `cli.py` too, so a Nix home profile
  containing both applications failed to build on the name collision.
  Everything now lives under one `corecycler` package (entry point
  `corecycler.main:main`); the packaging test pins the single-package
  invariant so nothing flat can return.

### Fixed (2026-07-16 truth-and-attribution session, ryzen-9950x3d forensics)

Field incident driving all of this: three freezes in one day during
validation while the kernel logged corrected Load-Store MCEs naming cores 9
and 12 — and the engine saw none of it, then stood ready to crash-penalize
core 7 (the deepest, most-proven offset) on the next resume.

- MCE detection had never fired: the sysfs machinecheck bankN files it
  counted are MCA control registers (constant `ffffffffffffffff`), not error
  counters, and the dmesg parser rejected the real AMD Zen decoded format
  (header killed by an info-pattern, `[Hardware Error]:` detail lines failing
  the token gate, `CPU:9` colon form never matching `CPU (\d+)`). The sysfs
  path is deleted; dmesg parsing is rewritten against the captured kernel
  lines from the incident (now regression fixtures); events carry CPU, bank,
  and CE/UE severity; both SMT siblings map to their physical core.
- Crash blame is now evidence first, never a guess: on resume after a reboot
  the engine harvests the kernel journal since the session's last activity
  (`journalctl _TRANSPORT=kernel`, cross-boot) and penalizes exactly the
  cores the kernel named. With no forensics, a persisted isolated hunt slot
  convicts its core;
  a single in-test core in the search flow keeps direct blame; anything
  ambiguous (multi-core set, or any crash under validation) triggers the
  isolated crash hunt — each suspect alone at its tuned value, every other
  core at stock, under stress + load transitions + idle watch, most suspect
  first. Two fruitless hunts pause the session for the owner instead of
  guessing. The old "penalize the most aggressive in-test core" rule is gone.
- Cross-core MCE evidence acts immediately: a corrected error on ANY core
  during ANY test backs that core off one step and demotes it to re-earn
  confirmation (uncorrected: full crash-grade penalty); its journal entry is
  kept un-survived. An error at stock (CO=0) is surfaced loudly as a non-CO
  problem instead of walking a zero offset.
- Multi-core stage verdicts no longer read only the first core: a detected
  failure on any core in a batch is reported for THAT core instead of
  vanishing behind core 0's pass (stage 2/3 pass verdicts were fictional).
- The CO drift warning compared live SMU values against session baselines,
  so reopening the app mid-validation reported the tuner's own confirmed
  offsets as foreign "drift" and promised to "restore baselines" — false on
  both counts. Drift now compares against the tuner's last journaled write
  and only fires when something outside the tuner changed the hardware.
- Clock-stretch sampling discards windows without sustained load (>= 90 %
  busy) instead of reporting boost/idle artifacts as stretch; the peak is now
  persisted per test (`peak_stretch_pct`) instead of living only in fail text.
- Stage 2/3 log lines claimed "simultaneous"/"half loaded" while
  CoreScheduler cycles cores one at a time — reworded to what actually runs
  (true parallel load is the validation-restructure work).
- Export/Validate read only `phase='confirmed'` and reported "no confirmed
  cores" on a fully HARDENED session; hardened cores are included now.

### Added (2026-07-17, durable narrative + login auto-resume)

- Schema v15: every narrative line the tuner emits is persisted to
  `tuner_events` (with boot id), so a session's story survives the terminal
  and reboots; resuming a session replays its recent story into the log.
- Login auto-resume: `corecycler --auto-resume [seconds]` waits for the
  system to settle, then resumes the active MID-RUN session (running or
  validating) — a paused session is a human choice and stays paused;
  quarantined/completed never qualify. The NixOS module gains
  `services.corecycler.autoResume.{enable,delaySeconds}` installing a login
  autostart entry; it runs sudo-less through the device-access group
  (SMU group-rw, MSR group-read, PM table world-read).
- Single-instance lock: a second corecycler exits immediately instead of
  fighting the first over the SMU.

### Added (2026-07-17, light-load coverage + real-world soak)

- The load class that actually crashes machines is now tested per core: a
  third default hardening tier runs the light-load spectrum (max-boost
  bursts, load transitions, idle watch) instead of sustained stress, and
  validation gains stage 5 — the same spectrum per core with every offset
  applied. Sustained-only testing passes cores that fail at max boost.
- Validation stage 6: the real-world soak. After a clean pass, the tuner
  applies the profile and just watches the kernel error stream (no
  synthetic load) while the machine is used normally; any hardware whisper
  demotes the named core and validation resumes after it re-earns. A dirty
  pass skips the soak; only the final clean pass earns it.
- Config: `validate_spectrum`/`spectrum_slot_seconds`,
  `validate_soak`/`soak_duration_seconds`, and hardening tiers accept
  `profile: spectrum`; all validated. Stage flow is a skip-chain (4 ->
  5 -> 6 -> finalize sentinel 7), so disabled stages fall through and the
  persisted cursor stays meaningful across versions.

### Changed (2026-07-17, simultaneous validation + observability)

- Validation stages 2/3 now genuinely run all target cores at once: one
  pinned stress process per core (`engine/parallel.py`), full package power
  draw, and per-core verdicts — every lane's pass/fail is logged, a failure
  names exactly its core, and launch failures fail closed (a missing binary
  behind taskset previously read as a clean pass).
- Live MCE polling no longer filters dmesg by level: AMD decoded
  corrected-error lines sit below err/warn and were silently invisible to
  the in-test detector (found live: a corrected error on an idle core during
  a validation slot left no trace). The line classifier is the filter.
- Two log surfaces: the human narrative stays at INFO on stderr; a rotating
  DEBUG file (`~/.local/share/corecycler/logs/corecycler.log`) records what
  verdicts drop — every dmesg poll and its events, every CO write with its
  survived state, and every validation-cursor save.
- Narration comments stripped repo-wide (175 lines): the source states
  timeless facts and constraints; the change story lives here.

### Changed (2026-07-16, incremental validation — schema v14)

- Validation progress is persisted after every transition
  (`tuner_sessions.validation_stage/index/half/dirty/requeue`): a reboot,
  app restart, or search interlude continues exactly where validation was.
  The old behavior restarted stage 1 for every core on every re-entry and
  every back-off — one field session logged 141 stage-1 tests (~12 h).
- A back-off now costs one re-test, not sixteen: a stage-1 failure retries
  only its own slot; a stage-2/3/4 failure backs off the FAILING core
  (per-core verdicts from phase 1), gives it one solo re-test with all
  offsets live, then reruns just the failed stage. Justification: raising
  one core's voltage cannot destabilize the others, so their coverage
  stays valid. Cores whose offset changed during a search interlude are
  detected by evidence (no stage-1 pass logged at their current best) and
  requeued automatically.
- DONE is stricter, not looser: if any back-off happened during a pass,
  one final complete validation pass must come through with zero
  back-offs before the profile is declared finished.

### Added (2026-07-16)

- PBO power limits (PPT W / TDC A / EDC A) captured into every tuning
  context (schema v13) and folded into the context identity — the same CO
  profile can be stable at PPT 200 W and unstable at 230 W. Read from the PM
  table with evidence-based Zen 5 header indices (live-verified on a
  9950X3D 0x620205: [2]=PPT limit, [3]=package power, [8]=TDC limit,
  [9]=TDC value, [63]=EDC-limit candidate); the old guessed [0..5] pair
  block decoded zeros and mislabeled every field on real Zen 5 silicon.
  Unknown table generations fail closed to "unknown" rather than store a
  mislabeled number.
- Schema v13: `tuning_contexts.ppt_limit_w/tdc_limit_a/edc_limit_a`,
  `tuner_sessions.unattributed_crashes/hunting_core`,
  `tuner_test_log.peak_stretch_pct`; fresh and migrated shapes stay
  identical; the DB-merge path carries the new columns.
- Tuner config: `hunt_slot_seconds` (default 60) and
  `max_unattributed_crash_hunts` (default 2), both validated.

### Fixed (2026-07-09 field-debug session, ryzen-9950x3d logs)

- mprime stale-results false-failure cascade: `cleanup(preserve_on_error=True)`
  left `results.txt` in place, `prepare()` never removed it, and mprime appends,
  so after one genuine failure every later test in that work dir re-parsed the
  old `FATAL ERROR` and failed at full duration. Observed live walking cores
  2/3/6 from -49/-44/-50 back to baseline one full 300 s "FAIL" at a time.
  Preserved post-mortem files are now renamed `failed-*`, `prepare()` cleans
  leftovers, and the scheduler polls `results.txt` every 5 s so a real error
  fails fast instead of at end-of-test.
- mprime patterns verified against Prime95 30.19b20 source (commonb.c): removed
  the benign `Worker stopped.` graceful-stop line from the fatal list (false
  positive), fixed the success pattern (`Self-test 4K passed!`, K-suffixed),
  corrected the torture-summary pattern, dropped folklore patterns with no
  source counterpart, and stopped writing `ResultsFile=`/`LogFile=` keys that
  mprime never reads.
- One database for sudo and non-sudo: history and settings paths resolved
  through `Path.home()`, so `sudo corecycler` silently used `/root/...` — a
  second database with divergent BIOS-change detection and invisible tuner
  sessions. All state now resolves to the INVOKING user (`SUDO_USER`),
  root-created files are chowned back, and any history the old bug left in
  `/root` is auto-merged into the user database once (source renamed
  `*.adopted`) via the new `HistoryDB.merge_from`.
- `sudo corecycler` aborted at startup (Qt xcb "could not connect to display",
  SIGABRT): sudo strips the display handshake env. main() now derives
  XDG_RUNTIME_DIR/WAYLAND_DISPLAY/XAUTHORITY from the invoking user's session
  and fails closed with an actionable message instead of Qt's abort when no
  display is reachable.
- Resume no longer penalizes plain app exits: crash detection (in_test flag +
  CO journal suspects) only fires when the machine actually REBOOTED since the
  session's last persisted write (`/proc/stat` btime); closing the app mid-test
  no longer walks good offsets away with a phantom "crash detected".
- Resume CO-drift warning no longer fires on the normal post-reboot state (SMU
  SRAM zeroed): `actual == 0` is expected, only a third value is drift.
- A hard crash at a CONFIRMED/HARDENED value now invalidates the confirmation:
  best_offset is demoted and the core re-enters backoff, so validation can no
  longer re-apply the exact value that crashed the machine (observed live on
  core 1 at -42). A multi-core validation crash penalizes only the most
  aggressive resident offset (matching the soft-fail policy) instead of
  demolishing the whole profile.
- Start-time/environment failures (missing binary, scheduler construction
  error, harness exception) now pause the tuner instead of being recorded as
  core stability failures that advance the search.
- Round-robin orders continue the cycle when the cursor core finishes instead
  of snapping back to core 0 (positional rotation), keeping cool-down fairness.
- Resuming a session mirrors its SAVED config into the Auto-Tuner panel, so
  the boxes show what is actually being executed.
- History tab detail pane: entering the tab auto-selected a session and then
  unconditionally cleared the detail, so it stayed collapsed until a top button
  was clicked; the 50/50 splitter math also no-oped before first layout. The
  detail now expands deterministically and the splitter state cannot
  degenerate.
- Every TunerPhase now has an explicit UI mapping (`gui/phase_style.py`,
  exhaustive at import): hardening/hardened cores no longer render as
  "pending", and abort resets the sidebar to each core's real phase.
- Fresh and migrated databases are now structurally identical (migration v12
  rebuilds `tuner_core_states` to the canonical NOT NULL shape), enforced by a
  fresh-equals-migrated schema test; plus WAL `busy_timeout` for concurrent
  access and an integrity `quick_check` on open that fails closed.

### Fixed (2026-07-09, poisoned-state prevention and exception honesty)

- Apparatus circuit breaker (`apparatus_failure_streak`, default 12): N
  consecutive FAILs on one core is physically implausible — every backoff step
  ADDS voltage and the midpoint jumps converge exponentially — so it means the
  test apparatus is lying, not the silicon (the stale-results.txt class:
  broken backend, corrupt work dir, dying disk). On trip the core rolls back
  to its most aggressive PROVEN pass (passes cannot be faked by a stale error
  file), poisoned backoff bounds are cleared, the core must re-confirm, and
  the tuner pauses loudly naming the suspicion.
- SMU revert failures now fail closed instead of being logged-and-forgotten:
  a failed post-test baseline revert leaves the aggressive offset RESIDENT,
  so the tuner pauses (search, thermal, and resume baseline-restore paths all
  covered) rather than marching on with poisoned hardware state.
- Unreadable `results.txt` is an apparatus fault, not a pass: parse_output
  previously swallowed the OSError and could silently pass a failing run; it
  now returns a "verdict unavailable" failure that the engine classifies as
  environment (pause), never as a stability verdict. Rapid-transition harness
  exceptions are classified the same way instead of as core instability.
- Global exception hooks (`sys.excepthook` + `threading.excepthook`): an
  uncaught exception logs the full traceback, force-stops the tuner (reverting
  CO toward baselines), and shows an error dialog — nothing can die silently
  mid-session anymore. Root logging is now actually configured (INFO to
  stderr; journald captures it), so the engine's root-cause breadcrumbs land
  somewhere instead of nowhere.
- Migration ALTERs no longer suppress all exceptions: the known
  partial-migration case is detected by an explicit column-existence check;
  any other failure raises instead of leaving a half-migrated schema marked
  as migrated. The impossible `create_context` fallback now raises a
  database-inconsistent error instead of returning a bogus id.
- Corrupt `settings.json` is preserved as `settings.json.corrupt` with a
  logged reason instead of being silently replaced by defaults; and
  `TunerConfig.from_json` logs which invalid/unknown fields it dropped.
- No-reboot resume no longer assumes zero baselines are resident: without a
  reboot the SMU still holds whatever was live at app exit (e.g. a mid-test
  offset), so the baseline is now written back explicitly; the reboot verdict
  is computed once and drives the drift check, crash detection, and baseline
  restore consistently. The display preflight respects an explicit
  `QT_QPA_PLATFORM` (offscreen/vnc/linuxfb need no display server).

### Fixed (2026-07-09, adversarial review + exhaustive state sweep)

- Startup/environment failures now revert the never-tested offset, persist
  the cleared in_test flag, and are handled BEFORE the journal is marked
  survived — previously the aggressive offset stayed resident during the
  pause, a later reboot+resume fabricated a crash verdict for a core that
  only had a missing binary, and the untested offset was journaled survived.
- Validation-stage scheduler failures route through the startup path instead
  of being logged as validate FAILs that backed off a healthy core.
- Engine self-pauses (apparatus breaker, SMU faults, startup) now enable the
  Resume button — previously every self-pause was a GUI dead end.
- resume()/validate_profile() refuse while a worker is still in flight —
  resuming under a live stress test rewrote SMU baselines beneath it (false
  PASS at an untested offset) and orphaned the worker thread.
- The apparatus breaker judges the search flow only: validation failures are
  legitimate consecutive backoffs, and isolation passes are not valid
  rollback evidence for the all-offsets-live context.
- Migration v12 runs in one transaction (an interrupted upgrade rolls back
  instead of bricking the DB), and the first sudo run no longer leaves the
  parent state directory root-owned.
- Exhaustive state-machine sweep (docs/tuner-state-spec.md, executed by
  tests/test_state_transition_spec.py: every phase x outcome x offset
  scenario through the real transitions) found and forced two fixes: a PASS
  at/beyond the recorded fail bound inverted the bounds and made the backoff
  binary search DIVERGE toward more aggressive values (failures now outrank
  passes — the search steps back inside the fail bound); and a persisted
  backoff row with best_offset NULL raised TypeError instead of failing
  closed to baseline.
- Evidence reconciliation on resume: a core claiming CONFIRMED/HARDENED at a
  non-baseline best with no logged pass to back it is demoted to re-confirm
  from its most aggressive proven pass (corruption or hand-edits cannot
  masquerade as proven results).
- Core-state sanity guard on the persistence boundary, both directions:
  offsets outside the sane CO range or negative counters raise instead of
  being written or loaded as truth.

### Added (2026-07-09, robustness infrastructure)

- The full unit/property suite now runs inside the nix package build
  (doCheck; offscreen Qt) — CI gates the artifact, not just packaging. The
  e2e subprocess replays stay in the dev loop (marked slow).
- `Path.home()`/`os.path.expanduser` are banned by lint outside
  `config/paths.py` (ruff TID251) — the split-database bug class is now
  unwritable.
- The closed-loop property fuzz additionally injects no-reboot APP EXITS
  (window closed/SIGKILL) at random points, exercising the no-penalty resume
  world alongside power-loss reboots.

### Added (2026-07-09)

- `docs/test-order-spec.md`: control-system spec chart for all five test
  orders (pick rule, cursor state, interruption/resume semantics, global
  invariants), executed by `tests/test_test_order_spec.py`.
- Duplicate-function guard (`tests/test_no_duplicate_functions.py`): identical
  function bodies in `src/` fail the suite; first catch (the `_item` table
  helper, duplicated in two tabs) extracted to `gui.widgets.table_item`.
- ruff enforced in the pre-commit gate (was configured but never wired); repo
  is lint-clean at line-length 120 (matching the codebase's de-facto style).

### Added

- Auto-tuner CO write-ahead journal: every Curve Optimizer write to the SMU is
  durably recorded before the hardware write, so any hard crash (idle, baseline
  restore, post-test revert, validation, or search) is attributable to the exact
  (core, value) that was resident when the machine died — not just to a core that
  happened to be mid-test.
- Resume-crash circuit breaker (`resume_crash_quarantine_threshold`, default 3):
  after that many consecutive crash-resumes with no surviving test in between, the
  tuner forces every core to stock (CO=0), quarantines the session, and reports an
  honest "unsafe" verdict instead of re-applying a profile that keeps crashing.
- Fail-closed thermal protection (`allow_missing_thermal_sensor`, default off):
  the tuner refuses to drive a stress test with no readable CPU temperature sensor
  unless explicitly allowed.
- End-to-end fault-injection test suite (`tests/test_tuner_faults.py`) covering
  unflagged hard crashes, unstable baselines, repeated resume-crashes, SMU write
  faults, the write-ahead journal, fail-closed thermal, and every test-order style.
- PBO power/current limit setters (PPT/TDC/EDC) now range-check their input and
  reject out-of-range values before any SMU write.

### Fixed

- Auto-tuner could enter an infinite resume-crash loop: an unstable baseline (or a
  crash that left no `in_test` flag) was re-applied verbatim on every resume. Crash
  backoff now treats CO=0 (stock) as the only axiomatically safe floor and an
  unstable baseline descends toward 0, so resume can never re-apply the value that
  crashed the machine, and the circuit breaker bounds the loop.
- The resume-crash circuit breaker now also engages during multi-core validation:
  a hard crash there was previously invisible to both crash detectors, so a profile
  that crashes only under combined load could be re-applied into the same crash on
  every resume.
- Per-core Curve Optimizer writes address the correct physical core on harvested and
  multi-CCD parts (5900X, 7900X, 9900X, 5600X, ...) by using the physical,
  gap-preserving core id Linux exposes (the kernel's own APIC-ID decode); the earlier
  SMU slot-probe heuristic was removed as unnecessary on Linux and unreliable
  (it depended on undocumented GET-on-disabled-slot firmware behavior).
- Backend pass/fail parsing treats a crash signal (including SIGILL and SIGFPE) as
  instability even after an earlier "passed" line, so an unstable offset is never
  reported as stable.
- Malformed kernel, sysfs, or config input (a non-decimal L3 cache id, a wrong-typed
  `config_json` field) now fails closed instead of crashing.

[Unreleased]: https://github.com/MindThaApp/zenwatt

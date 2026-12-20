# ZenWatt for Windows

The Windows version of ZenWatt as its own app. Spec: [docs/specs/zenwatt-windows.md](../docs/specs/zenwatt-windows.md).

## Slice 1: read-only

- Detects the CPU (CPUID), the PawnIO driver, Ryzen Master (driver service and running app).
- Reads the BIOS Curve Optimizer value of every core, the PBO scalar, the boost limit and (Zen 5) the PPT/TDC/EDC
  limits, through the elevated `ZenWatt.Smu.exe` helper. The helper sends only the read messages `0xD5`, `0x6D` and
  `0x6E`, refreshes the PM table the same way monitoring tools do, and never calls a write function.
- Proves the Windows-core to SMU-slot map from each CCD's core-disable fuse; without it, values are shown by slot only.
- Lists WHEA, bugcheck and unexpected-shutdown records from the System event log.
- One state model (`AppStateModel`) with one status line and one primary action per state.

Supported first: Zen 4 (Raphael) and Zen 5 (Granite Ridge) desktop.

## Build and test

```powershell
dotnet test tests/ZenWatt.Core.Tests
dotnet build src/ZenWatt.App -c Release
```

The helper is published into `smu\` next to `ZenWatt.exe`. Reports go to `%LOCALAPPDATA%\ZenWatt\baseline\`, one new
file per read. Debug builds accept `ZENWATT_DEMO=<state>` to show any state without hardware changes.

# Third-party notices

- **LibreHardwareMonitorLib** (MPL-2.0), <https://github.com/LibreHardwareMonitor/LibreHardwareMonitor>. Used for the
  signed PawnIO module blobs it embeds; the PawnIO device protocol in `ZenWatt.Smu/PawnIoModule.cs` follows its
  `KernelDriver/PawnIo/PawnIo.cs`.
- **PawnIO modules** RyzenSMU and AMDFamily17 (LGPL-2.1-or-later), namazso, <https://github.com/namazso/PawnIO.Modules>.
- SMU command ids, CO encoding, fuse addresses and PM table indexes are ported from the Linux ZenWatt in this
  repository (GPL-3.0-or-later), which credits ZenStates-Core and ryzen_smu.
- **CoreCycler** (CC BY-NC-SA 4.0), sp00n, <https://github.com/sp00n/corecycler>. Not included and not modified:
  ZenWatt runs the copy the user downloaded, from a work copy, with a config built from CoreCycler's own defaults. No
  CoreCycler code is part of ZenWatt.

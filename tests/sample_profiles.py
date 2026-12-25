"""A few saved profiles for the tests; the app itself ships only the built-in Stock."""

from corecycler.profiles import store
from corecycler.profiles import workload as wl

_ROWS = (
    ("Game GPU-heavy", 4200, 2900, (120, 120, 120), {"flat_power": True}),
    ("Game CPU-heavy", 4800, 2400, (120, 120, 120), {"flat_power": True}),
    ("AI GPU", 3500, None, (120, 120, 120), {"flat_power": True}),
    ("AI CPU", 4800, 1500, (120, 120, 140), {}),
    ("Quiet", 3800, 1800, (45, 45, 55), {"mode": "power-saving"}),
    ("Max", 4800, None, (140, 140, 160), {}),
)


def write(directory=None) -> None:
    directory = directory or store.default_dir()
    directory.mkdir(parents=True, exist_ok=True)
    for name, fmax, igpu, (stapm, slow, fast), more in _ROWS:
        prof = wl.WorkloadProfile(
            name, fmax_mhz=fmax, igpu_max_mhz=igpu, stapm_w=stapm, slow_w=slow, fast_w=fast, **more
        )
        store.create(directory, prof)

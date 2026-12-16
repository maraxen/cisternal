"""S1 probe: is the Monday auth-renewal window ever 'active'? Pure Python, no ssh, no network."""
import datetime

from myxcel.config import load_profile
from myxcel.connect import active_maintenance_windows

prof = load_profile("engaging")
for w in prof.maintenance_windows:
    print(f"window name={w.name!r} schedule={w.schedule} duration_hours={w.duration_hours}")
cases = {
    "monday_2026-12-21_10:00": datetime.datetime(2026, 12, 21, 10, 0),
    "3rd_tuesday_2026-12-15_02:00": datetime.datetime(2026, 12, 15, 2, 0),
    "3rd_tuesday_2026-12-15_05:00": datetime.datetime(2026, 12, 15, 5, 0),
}
for label, now in cases.items():
    active = [w.name for w, _s, _e in active_maintenance_windows(prof.maintenance_windows, now)]
    print(f"{label} active={active}")

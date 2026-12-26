"""Decode observed SunSpec storage controls without retaining stale intent."""

# Raw StorCtl_Mod, InWRte, OutWRte in hundredths of one percent.
STORAGE_MODES = {
    0: (0, 10000, 10000),
    1: (1, 10000, 10000),
    2: (2, 10000, 10000),
    3: (3, 10000, 10000),
    4: (2, 10000, 0),
    5: (1, 0, 10000),
    6: (3, 10000, 0),
    7: (3, 0, 10000),
}

# Allowed observed modes, register direction, sign. Forced grid power uses
# the opposite register with a negative rate, unlike a positive ceiling.
STORAGE_RATES = {
    "charge_limit": ((1, 3, 6), "charge", 1),
    "discharge_limit": ((2, 3, 7), "discharge", 1),
    "grid_charge_power": ((4,), "discharge", -1),
    "grid_discharge_power": ((5,), "charge", -1),
}


def observed_storage_mode(mode, charge_rate, discharge_rate, requested=None):
    """Prefer observed registers, keeping intent only for ambiguous zero rates."""
    if mode == 0:
        return 0
    if mode not in (1, 2, 3):
        return None
    if mode & 2 and discharge_rate < 0:
        return 4
    if mode & 1 and charge_rate < 0:
        return 5
    if mode == 2 and discharge_rate == 0 and requested in (2, 4):
        return requested
    if mode == 1 and charge_rate == 0 and requested in (1, 5):
        return requested
    if mode & 2 and discharge_rate == 0:
        return 6
    if mode & 1 and charge_rate == 0:
        return 7
    return mode


def storage_rate_watts(raw_rate, base_watts):
    """Convert signed SunSpec InOutWRte (scale -2 percent) to watts."""
    return round(raw_rate * base_watts / 10000)

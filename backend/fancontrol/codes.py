"""Stable numeric codes for SQLite samples and API introspection."""

from __future__ import annotations

from fancontrol.safety import SafetyFlag

MODE_CODES: dict[str, int] = {
    "idrac_auto": 0,
    "curve": 1,
    "manual": 2,
    "emergency": 3,
    "learn": 4,
    "optimized": 5,
}

# Highest-severity wins when multiple flags are set.
SAFETY_CODE_SEVERITY: list[tuple[SafetyFlag, int]] = [
    (SafetyFlag.FAN_FAILURE, 5),
    (SafetyFlag.IPMI_FAILURE, 4),
    (SafetyFlag.STALE, 3),
    (SafetyFlag.EMERGENCY_TEMP, 2),
    (SafetyFlag.AUTO_TEMP, 1),
]

SAFETY_CODES: dict[str, int] = {
    "ok": 0,
    "auto_temp": 1,
    "emergency_temp": 2,
    "stale": 3,
    "ipmi_failure": 4,
    "fan_failure": 5,
}


def safety_code_from_flags(flags: set[SafetyFlag]) -> int:
    """Return the highest-severity safety code for the active flag set."""
    best = 0
    for flag, code in SAFETY_CODE_SEVERITY:
        if flag in flags:
            best = max(best, code)
    return best
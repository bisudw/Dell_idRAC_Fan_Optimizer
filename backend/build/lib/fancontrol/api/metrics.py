"""Prometheus text exposition at /metrics."""

from __future__ import annotations

from fancontrol.codes import MODE_CODES, safety_code_from_flags
from fancontrol.engine import Engine
from fancontrol.safety import SafetyFlag


def render_prometheus(engine: Engine) -> str:
    snap = engine.collector.state.latest
    lines: list[str] = []

    def gauge(name: str, help_: str, samples: list[tuple[str, float]]) -> None:
        lines.append(f"# HELP {name} {help_}")
        lines.append(f"# TYPE {name} gauge")
        for labels, value in samples:
            lines.append(f"{name}{labels} {value}")

    gauge("fancontrol_cpu_temp_celsius", "CPU package temperature",
          [(f'{{socket="{s.socket}"}}', s.temp_c) for s in snap.sockets if s.temp_c is not None])
    gauge("fancontrol_cpu_load_percent", "CPU load per socket",
          [(f'{{socket="{s.socket}"}}', s.load_pct) for s in snap.sockets])
    gauge("fancontrol_fan_rpm", "Fan speed", [(f'{{fan="{i}"}}', f.rpm) for i, f in enumerate(snap.fans)])
    cmd = engine.commanded_pcts or []
    gauge("fancontrol_fan_command_percent", "Commanded fan duty (absent under iDRAC auto)",
          [(f'{{fan="{i}"}}', p) for i, p in enumerate(cmd)])
    for name, val in (("inlet", snap.inlet_temp), ("exhaust", snap.exhaust_temp)):
        if val is not None:
            gauge(f"fancontrol_{name}_temp_celsius", f"{name} temperature", [("", val)])
    if snap.power_w is not None:
        gauge("fancontrol_power_watts", "System power draw", [("", snap.power_w)])
    gauge("fancontrol_mode", "Effective control mode code",
          [(f'{{mode="{engine.effective_mode}"}}', MODE_CODES[engine.effective_mode])])
    flags = engine.safety.state.flags
    gauge("fancontrol_safety_trip", "1 when any safety rule is active", [("", 0 if SafetyFlag.OK in flags else 1)])
    gauge("fancontrol_safety_code", "Highest-severity safety code", [("", safety_code_from_flags(flags))])
    return "\n".join(lines) + "\n"

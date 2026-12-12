"""Prometheus text metrics."""

from __future__ import annotations

from fancontrol.engine import Engine
from fancontrol.safety import SafetyFlag


def render_prometheus(engine: Engine) -> str:
    lines: list[str] = []
    snap = engine.collector.state.latest
    t_max = engine.safety.max_cpu_temp(snap)
    lines.append("# HELP fancontrol_max_cpu_temp_c Maximum CPU package temp")
    lines.append("# TYPE fancontrol_max_cpu_temp_c gauge")
    lines.append(f"fancontrol_max_cpu_temp_c {t_max if t_max is not None else 0}")
    lines.append("# HELP fancontrol_mode Effective control mode (encoded)")
    lines.append("# TYPE fancontrol_mode gauge")
    lines.append(f'fancontrol_mode{{mode="{engine._effective_mode}"}} 1')
    for i, f in enumerate(snap.fans):
        lines.append(f"fancontrol_fan_rpm{{fan=\"{i}\"}} {f.rpm}")
    ok = 0 if SafetyFlag.OK in engine.safety.state.flags else 1
    lines.append(f"fancontrol_safety_trip {ok}")
    return "\n".join(lines) + "\n"
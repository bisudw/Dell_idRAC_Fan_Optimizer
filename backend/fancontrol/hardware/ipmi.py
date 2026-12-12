"""Real R720 hardware backend: ipmitool + sysfs coretemp.

Imports cleanly on Windows; actual IPMI paths only run on Linux.
"""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from fancontrol.config import HardwareConfig
from fancontrol.hardware.base import FanCommand, FanReading, PartialSnapshot, SocketReading

logger = logging.getLogger(__name__)

IPMI_TIMEOUT_S = 5.0
FAN_SDR_RE = re.compile(
    r"^(?P<name>Fan\d+)\s*(?:RPM)?\s*\|[^|]*\|[^|]*\|[^|]*\|\s*(?P<rpm>\d+)\s*RPM",
    re.IGNORECASE,
)
TEMP_SDR_RE = re.compile(
    r"^(?P<label>[^|]+)\s*\|[^|]*\|[^|]*\|[^|]*\|\s*(?P<val>[\d.]+)",
)
PWR_SDR_RE = re.compile(r"Pwr Consumption.*\|\s*([\d.]+)\s*Watts", re.IGNORECASE)


def _clamp_pct(pct: int) -> int:
    """Final guard before a value reaches the BMC: 0x00..0x64 only."""
    return max(0, min(100, int(pct)))


@dataclass
class _HwmonCoretemp:
    """Cached sysfs layout for one coretemp hwmon instance (one CPU package)."""

    socket: int
    package_input: Path | None
    core_inputs: list[Path] = field(default_factory=list)


class IpmiBackend:
    """In-band ipmitool + /sys/class/hwmon coretemp on the R720 OS."""

    def __init__(
        self,
        cfg: HardwareConfig,
        *,
        sysfs_hwmon_root: Path | None = None,
        sysfs_cpu_root: Path | None = None,
    ) -> None:
        self._cfg = cfg
        self.fan_count = cfg.fan_count
        self.socket_count = cfg.socket_count
        self.is_mock = False
        self.fan_control_supported = True
        self._manual_mode = False
        self._last_fan_pcts: list[int] | None = None
        self._last_cmd_ts = 0.0
        self._failures = 0
        self._ipmi_lock = asyncio.Lock()
        self._sync_auto_restored = False
        self._hwmon_root = sysfs_hwmon_root or Path("/sys/class/hwmon")
        self._cpu_root = sysfs_cpu_root or Path("/sys/devices/system/cpu")
        self._coretemp_dirs: list[_HwmonCoretemp] = []
        self._cpu_to_socket: dict[int, int] = {}
        self._sdr_args: list[str] = []  # ["-S", cache] once the SDR cache exists
        self._last_auto_ts = 0.0
        self._last_manual_ts = 0.0

    @property
    def consecutive_fan_cmd_failures(self) -> int:
        return self._failures

    async def startup(self) -> None:
        if sys.platform != "linux":
            logger.warning("IPMI backend on non-Linux: fan_control_supported=false")
            self.fan_control_supported = False
            return
        self._discover_coretemp()
        self._discover_cpu_topology()
        if not self._coretemp_dirs:
            logger.warning("coretemp not found (modprobe coretemp?); using slower IPMI CPU temps")
        info = await self._run_ipmi("mc", "info")
        if info:
            for line in info.splitlines():
                if "Firmware Revision" in line:
                    logger.info("iDRAC firmware: %s", line.strip())
        await self._prepare_sdr_cache()
        ok = await self._probe_fan_raw()
        if not ok:
            self.fan_control_supported = False
            logger.error("Raw fan commands not supported; staying in iDRAC auto only")

    async def _prepare_sdr_cache(self) -> None:
        """Dump the SDR repository once so later `sdr type` reads skip the slow scan."""
        path = self._cfg.sdr_cache_path
        if not path:
            return
        out = await self._run_ipmi("sdr", "dump", path)
        if out is not None and Path(path).is_file():
            self._sdr_args = ["-S", path]
            logger.info("Using SDR cache %s", path)
        else:
            logger.warning("SDR cache unavailable; using live SDR reads")

    async def shutdown(self) -> None:
        if self.fan_control_supported:
            await self._set_idrac_auto(force=True)

    def restore_auto_sync(self) -> None:
        """Crash/atexit path — must not use asyncio."""
        if self._sync_auto_restored:
            return
        self._sync_auto_restored = True
        self._manual_mode = False
        self._auto_sync_cmd()

    def _auto_sync_cmd(self) -> bool:
        """Blocking `raw 0x30 0x30 0x01 0x01` (iDRAC auto). Returns success."""
        if sys.platform != "linux":
            return False
        try:
            res = subprocess.run(
                [self._cfg.ipmitool, "raw", "0x30", "0x30", "0x01", "0x01"],
                timeout=IPMI_TIMEOUT_S,
                capture_output=True,
                check=False,
            )
        except Exception:
            logger.exception("sync restore to iDRAC auto failed")
            return False
        if res.returncode != 0:
            logger.error("sync restore to iDRAC auto failed: exit %s", res.returncode)
            return False
        logger.info("sync restore: iDRAC auto")
        return True

    def _discover_cpu_topology(self) -> None:
        if not self._cpu_root.is_dir():
            return
        for cpu_dir in sorted(self._cpu_root.glob("cpu[0-9]*")):
            try:
                pkg = int((cpu_dir / "topology" / "physical_package_id").read_text().strip())
                cpu_n = int(cpu_dir.name.replace("cpu", ""))
                self._cpu_to_socket[cpu_n] = pkg
            except (OSError, ValueError):
                continue

    def _discover_coretemp(self) -> None:
        """Build per-hwmon-dir map once — each coretemp dir is one physical package."""
        self._coretemp_dirs.clear()
        if not self._hwmon_root.is_dir():
            return
        for h in sorted(self._hwmon_root.iterdir()):
            try:
                if (h / "name").read_text().strip() != "coretemp":
                    continue
            except OSError:
                continue
            socket: int | None = None
            package_input: Path | None = None
            core_inputs: list[Path] = []
            for label_file in sorted(h.glob("temp*_label")):
                try:
                    label = label_file.read_text().strip()
                except OSError:
                    continue
                idx = label_file.name.replace("temp", "").replace("_label", "")
                inp = h / f"temp{idx}_input"
                if not inp.is_file():
                    continue
                m = re.match(r"Package id (\d+)", label)
                if m:
                    socket = int(m.group(1))
                    package_input = inp
                elif label.startswith("Core"):
                    core_inputs.append(inp)
            if socket is not None:
                self._coretemp_dirs.append(
                    _HwmonCoretemp(socket=socket, package_input=package_input, core_inputs=core_inputs)
                )

    def _read_coretemps(self) -> list[SocketReading]:
        now = time.time()
        readings: dict[int, SocketReading] = {}
        for entry in self._coretemp_dirs:
            sock = entry.socket
            r = readings.setdefault(sock, SocketReading(socket=sock))
            if entry.package_input:
                try:
                    t = int(entry.package_input.read_text().strip()) / 1000.0
                    r.temp_c = t
                    r.temp_ts = now
                    r.core_max_c = t
                except (OSError, ValueError):
                    r.temp_c = None
            core_max: float | None = None
            for inp in entry.core_inputs:
                try:
                    ct = int(inp.read_text().strip()) / 1000.0
                except (OSError, ValueError):
                    continue
                core_max = ct if core_max is None else max(core_max, ct)
            if core_max is not None:
                if r.core_max_c is None:
                    r.core_max_c = core_max
                else:
                    r.core_max_c = max(r.core_max_c, core_max)
        loads = self._socket_loads()
        out: list[SocketReading] = []
        for s in range(self.socket_count):
            r = readings.get(s, SocketReading(socket=s))
            if s in loads:
                r.load_pct = loads[s]
            out.append(r)
        return out

    def _socket_loads(self) -> dict[int, float]:
        per_cpu = psutil.cpu_percent(percpu=True, interval=None)
        acc: dict[int, list[float]] = {}
        for i, pct in enumerate(per_cpu):
            sock = self._cpu_to_socket.get(i, 0)
            acc.setdefault(sock, []).append(pct)
        return {s: sum(v) / len(v) if v else 0.0 for s, v in acc.items()}

    async def read_fast(self) -> PartialSnapshot:
        ts = time.time()
        if sys.platform == "linux":
            sockets = self._read_coretemps()
        else:
            sockets = [SocketReading(socket=i, temp_c=None) for i in range(self.socket_count)]
        return PartialSnapshot(ts=ts, sockets=sockets)

    async def read_slow(self) -> PartialSnapshot:
        ts = time.time()
        # Lock per call, not across all three: a fan command must be able to slip in
        # between slow SDR reads instead of waiting up to 3 x IPMI_TIMEOUT_S.
        fan_out = await self._run_ipmi(*self._sdr_args, "sdr", "type", "fan")
        temp_out = await self._run_ipmi(*self._sdr_args, "sdr", "type", "temperature")
        pwr_out = await self._run_ipmi(*self._sdr_args, "sdr", "type", "current")

        fans: list[FanReading] | None = None
        fans_ts: float | None = None
        parsed = self._parse_fans(fan_out or "")
        if fan_out is not None and parsed:
            fans = parsed
            fans_ts = ts

        inlet = exhaust = None
        inlet_ts = exhaust_ts = None
        cpu_temps: list[float] = []
        if temp_out:
            inlet, exhaust, cpu_temps = self._parse_temps(temp_out)
            if inlet is not None:
                inlet_ts = ts
            if exhaust is not None:
                exhaust_ts = ts

        power = self._parse_power(pwr_out or "") if pwr_out else None
        power_ts = ts if power is not None else None
        if power is None:
            dcmi = await self._run_ipmi("dcmi", "power", "reading")
            if dcmi:
                m = re.search(r"Instantaneous power reading:\s*([\d.]+)", dcmi)
                if m:
                    power = float(m.group(1))
                    power_ts = ts

        sockets = self._read_coretemps() if sys.platform == "linux" else []
        for i, t in enumerate(cpu_temps):
            if i >= self.socket_count:
                break
            while len(sockets) <= i:
                sockets.append(SocketReading(socket=len(sockets)))
            if sockets[i].temp_c is None:
                sockets[i].temp_c = t
                sockets[i].temp_ts = ts
        return PartialSnapshot(
            ts=ts,
            sockets=sockets if sockets else None,
            inlet_temp=inlet,
            exhaust_temp=exhaust,
            inlet_ts=inlet_ts,
            exhaust_ts=exhaust_ts,
            fans=fans,
            fans_ts=fans_ts,
            power_w=power,
            power_ts=power_ts,
        )

    def _parse_fans(self, text: str) -> list[FanReading]:
        by_idx: dict[int, int] = {}
        for line in text.splitlines():
            m = FAN_SDR_RE.match(line.strip())
            if not m:
                continue
            name = m.group("name")
            idx = int(re.search(r"\d+", name).group()) - 1  # type: ignore[union-attr]
            by_idx[idx] = int(m.group("rpm"))
        if not by_idx:
            return []
        return [
            FanReading(
                rpm=by_idx.get(i, 0),
                cmd_pct=self._last_fan_pcts[i] if self._last_fan_pcts else None,
            )
            for i in range(self.fan_count)
        ]

    def _parse_temps(
        self, text: str
    ) -> tuple[float | None, float | None, list[float]]:
        inlet = exhaust = None
        unnamed: list[float] = []
        for line in text.splitlines():
            m = TEMP_SDR_RE.match(line.strip())
            if not m:
                continue
            label = m.group("label").strip()
            val = float(m.group("val"))
            if "Inlet" in label:
                inlet = val
            elif "Exhaust" in label:
                exhaust = val
            elif label == "Temp" or label.startswith("Temp"):
                unnamed.append(val)
        return inlet, exhaust, unnamed[: self.socket_count]

    def _parse_power(self, text: str) -> float | None:
        for line in text.splitlines():
            m = PWR_SDR_RE.search(line)
            if m:
                return float(m.group(1))
        return None

    async def apply_command(self, cmd: FanCommand) -> None:
        if not self.fan_control_supported:
            # We never took control, so iDRAC is already in charge; nothing to send.
            return
        try:
            if cmd.kind == "idrac_auto":
                await self._set_idrac_auto()
            elif cmd.kind == "noop":
                pass
            elif cmd.kind == "global_pct":
                assert cmd.global_pct is not None
                await self._set_global_pct(cmd.global_pct)
            elif cmd.kind == "per_fan":
                assert cmd.fan_pcts is not None
                await self._set_per_fan(cmd.fan_pcts)
            self._failures = 0
        except Exception:
            self._failures += 1
            raise

    async def _set_idrac_auto(self, *, force: bool = False) -> None:
        # Safety holds auto for many ticks; re-sending every tick would only compete
        # with sensor reads for the IPMI lock. Re-assert every 30 s in case something
        # else (another tool, an iDRAC reset) switched the BMC back to manual.
        if not force and not self._manual_mode and time.time() - self._last_auto_ts < 30.0:
            return
        await self._raw_fan_mode(auto=True)
        self._manual_mode = False
        self._last_fan_pcts = None
        self._last_auto_ts = time.time()

    async def _ensure_manual(self) -> None:
        """Enable manual mode on transition and re-assert it every 30 s.

        Something outside this process (a BMC reset, another tool, a second instance
        exiting) can switch the BMC back to auto; speed commands are then ignored and
        we would believe we control fans that iDRAC is driving. Re-asserting closes
        that gap; the speeds are re-sent right after.
        """
        if self._manual_mode and time.time() - self._last_manual_ts < 30.0:
            return
        await self._raw_fan_mode(auto=False)
        self._manual_mode = True
        self._last_manual_ts = time.time()
        self._last_fan_pcts = None  # force the speed commands that follow

    async def _set_global_pct(self, pct: int) -> None:
        await self._ensure_manual()
        pcts = [pct] * self.fan_count
        if self._should_send(pcts):
            await self._raw_set_all(pct)
            self._last_fan_pcts = pcts
            self._last_cmd_ts = time.time()

    async def _set_per_fan(self, pcts: list[int]) -> None:
        await self._ensure_manual()
        if self._should_send(pcts):
            for i, p in enumerate(pcts):
                await self._raw_set_fan(i, p)
            self._last_fan_pcts = list(pcts)
            self._last_cmd_ts = time.time()

    def _should_send(self, pcts: list[int]) -> bool:
        if self._last_fan_pcts is None or self._last_fan_pcts != pcts:
            return True
        return (time.time() - self._last_cmd_ts) >= 30.0

    async def _probe_fan_raw(self) -> bool:
        """Check raw fan commands work by switching manual on and straight back to auto."""
        out = await self._run_ipmi("raw", "0x30", "0x30", "0x01", "0x00")
        if out is None:
            return False
        self._manual_mode = True
        try:
            await self._set_idrac_auto(force=True)
            return True
        except Exception:
            # Manual was enabled but auto could not be restored: try the sync path
            # so the BMC is not left holding whatever speed it had.
            logger.exception("probe: restoring iDRAC auto failed")
            self._auto_sync_cmd()
            self._manual_mode = False
            return False

    async def _raw_fan_mode(self, *, auto: bool) -> None:
        flag = "0x01" if auto else "0x00"
        async with self._ipmi_lock:
            await self._exec_ipmi("raw", "0x30", "0x30", "0x01", flag)

    async def _raw_set_all(self, pct: int) -> None:
        hx = f"0x{_clamp_pct(pct):02x}"
        async with self._ipmi_lock:
            await self._exec_ipmi("raw", "0x30", "0x30", "0x02", "0xff", hx)

    async def _raw_set_fan(self, index: int, pct: int) -> None:
        if not 0 <= index < self.fan_count:
            raise ValueError(f"fan index {index} out of range")
        hx_fan = f"0x{index:02x}"
        hx_pct = f"0x{_clamp_pct(pct):02x}"
        async with self._ipmi_lock:
            await self._exec_ipmi("raw", "0x30", "0x30", "0x02", hx_fan, hx_pct)

    async def _run_ipmi(self, *args: str) -> str | None:
        """Run a read-only ipmitool call under the IPMI lock; None on failure."""
        try:
            async with self._ipmi_lock:
                return await self._exec_ipmi(*args)
        except Exception as e:
            logger.warning("ipmitool %s failed: %s", args, e)
            return None

    async def _exec_ipmi(self, *args: str) -> str:
        cmd = [self._cfg.ipmitool, *args]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=IPMI_TIMEOUT_S)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"ipmitool timeout: {args}") from None
        if proc.returncode != 0:
            raise RuntimeError(
                f"ipmitool exit {proc.returncode}: {stderr.decode(errors='replace')}"
            )
        return stdout.decode(errors="replace")
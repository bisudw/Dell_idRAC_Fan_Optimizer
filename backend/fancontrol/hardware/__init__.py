"""Hardware backends for fan control and sensor reads."""

from fancontrol.hardware.base import FanCommand, HardwareBackend, SocketReading

__all__ = ["HardwareBackend", "FanCommand", "SocketReading"]
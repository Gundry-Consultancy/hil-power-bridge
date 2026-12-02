"""hil_power_bridge: hardware-agnostic DUT power control, plus the hooks that
make Brent's WipperSnapper HIL harness (hil/ on add-hil-ci-cd) use it."""

from .core import PowerBridge, PowerError, PowerMap, Target, UnknownTarget

__all__ = ["PowerBridge", "PowerError", "PowerMap", "Target", "UnknownTarget"]
__version__ = "0.1.0"

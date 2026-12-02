"""Pluggable ``pwm_input`` probes for Brent's PWM tests.

A board entry's probe picks a type; every type gives the same API as
Brent's hil_probe.PulseInProbe (pin_map, capture, measure, count_pulses,
start_record/stop_record, level, close):

  pi_gpio           host GPIO edges via gpiod (Brent's own probe, as a backend)
  serial_pulsein    a microcontroller running firmware/pulse_counter over USB serial
  sump              any SUMP/OLS logic analyser (Bus Pirate 5/6/7, RP2 SUMP, ...)
  sigrok            any sigrok-cli device (24 MHz 8-ch fx2lafw analysers, ...)
  esp_usbip_bridge  an esp-usbip-bridge's logic capture (proposed API extension)
  p4hil             adafruit esp-harness ("P4HIL") over its SCPI CDC port
  siglent_scpi      a networked Siglent scope (measures, doesn't timestamp)

Each probe declares its Capabilities (kinds digital/analog/power, channels,
max samples or edges per second, edge resolution, bandwidth, host-clock
recording, decode); base.require(probe, signal_hz, ...) skips a test whose
signal the probe can't follow at oversample x (default 2).

Reserved for later: ``wch_metro`` (WCH Metro: USB / Ethernet / logic
capture / DUT manipulation) and ``ppk2`` (Nordic PPK2: supply + current,
kind "power", once the power bus is muxed).

make_probe(config) builds one; the pytest plugin routes Brent's
hil_probe.PulseInProbe(config) here (see pytest_plugin.install_probes).
"""

from __future__ import annotations

from .base import (Capabilities, Capture, PulseProbe, PulseProbeError,
                   PulseProbeTimeout, fail, require)


def _edge_probe(backend_cls):
    def make(config):
        return PulseProbe(backend_cls(config), config.get("pin_map"),
                          name=f"{config['type']} probe")
    return make


def _siglent(config):
    from .siglent import SiglentPulseProbe
    return SiglentPulseProbe(config)


def _lazy(module, cls):
    def load(config):
        import importlib
        mod = importlib.import_module(f"{__name__}.{module}")
        return _edge_probe(getattr(mod, cls))(config)
    return load


# type -> factory(config) -> probe
PROBE_FACTORIES = {
    "pi_gpio": _lazy("gpiod_backend", "GpiodBackend"),
    "serial_pulsein": _lazy("serial_pulsein", "SerialPulseInBackend"),
    "sump": _lazy("sump", "SumpBackend"),
    "sigrok": _lazy("sigrok", "SigrokBackend"),
    "esp_usbip_bridge": _lazy("usbip_bridge", "UsbipBridgeBackend"),
    "p4hil": _lazy("p4hil", "P4HilBackend"),
    "siglent_scpi": _siglent,
}
PROBE_TYPES = tuple(PROBE_FACTORIES)
RESERVED_TYPES = ("wch_metro", "ppk2")


def make_probe(config):
    """A pwm_input probe for a board entry's probe config."""
    probe_type = (config or {}).get("type")
    if probe_type in RESERVED_TYPES:
        fail(f"pwm_input probe type {probe_type!r} is reserved but not "
             f"implemented yet")
    factory = PROBE_FACTORIES.get(probe_type)
    if factory is None:
        fail(f"pwm_input probe 'type' must be one of {PROBE_TYPES}, got "
             f"{probe_type!r}")
    try:
        return factory(config)
    except (ValueError, KeyError) as e:
        fail(f"{probe_type} pwm_input probe: {e}")


__all__ = ["Capabilities", "require", "Capture", "PulseProbe", "PulseProbeError", "PulseProbeTimeout",
           "PROBE_FACTORIES", "PROBE_TYPES", "make_probe"]

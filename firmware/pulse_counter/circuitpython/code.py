# hil-pulse for CircuitPython: a USB-serial pulse capture probe for
# hil_power_bridge's "serial_pulsein" pwm_input probe type, using
# pulseio.PulseIn. Runs on the usb_cdc data port (enabled by boot.py), so
# the console/REPL stays free; point the probe's "port" at the second CDC
# interface.
#
# Protocol (one "\n"-terminated line each way):
#   *IDN?                        -> hil-pulse,circuitpython,1
#   CAP <pin> <window_us> <max>  -> CAP <initial 0|1> <n> <t1> ... <tn>
#   LVL? <pin>                   -> 0 | 1   (pull-down on)
#   anything else                -> ERR <message>
# <pin> is a board pin name (D5, GP16, IO21, ...). PulseIn gives pulse
# durations, not the time to the first edge, so t1 is reported as 0; the
# rest are cumulative. Durations cap at 65535us (PulseIn's limit).

import time

import board
import digitalio
import pulseio
import usb_cdc

port = usb_cdc.data or usb_cdc.console


def reply(text):
    port.write((text + "\n").encode())


def pin_named(name):
    pin = getattr(board, name, None)
    if pin is None:
        raise ValueError("bad pin " + name)
    return pin


def read_level(pin, pull=None):
    with digitalio.DigitalInOut(pin) as io:
        io.direction = digitalio.Direction.INPUT
        io.pull = pull
        time.sleep(0.01 if pull else 0)
        return io.value


def capture(name, window_us, max_edges):
    pin = pin_named(name)
    initial = read_level(pin)
    max_pulses = max(1, max_edges - 1)
    with pulseio.PulseIn(pin, maxlen=max_pulses, idle_state=initial) as p:
        p.clear()
        p.resume()
        deadline = time.monotonic_ns() + window_us * 1000
        while time.monotonic_ns() < deadline and len(p) < max_pulses:
            pass
        p.pause()
        durations = [p[i] for i in range(len(p))]
    edges = [0] if durations else []
    t = 0
    for d in durations:
        t += d
        edges.append(t)
    edges = edges[:max_edges]
    reply("CAP %d %d %s" % (1 if initial else 0, len(edges),
                            " ".join(str(e) for e in edges)))


buf = b""
while True:
    if not port.in_waiting:
        continue
    buf += port.read(port.in_waiting)
    while b"\n" in buf:
        line, buf = buf.split(b"\n", 1)
        parts = line.decode().strip().split()
        try:
            if parts == ["*IDN?"]:
                reply("hil-pulse,circuitpython,1")
            elif len(parts) == 4 and parts[0] == "CAP":
                capture(parts[1], int(parts[2]), int(parts[3]))
            elif len(parts) == 2 and parts[0] == "LVL?":
                v = read_level(pin_named(parts[1]), digitalio.Pull.DOWN)
                reply("1" if v else "0")
            else:
                reply("ERR unknown command")
        except Exception as e:  # pylint: disable=broad-except
            reply("ERR " + str(e))

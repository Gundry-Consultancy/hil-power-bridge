import time

from hil_power_bridge.uart_emulator import Pms5003Emulator


class _Ser:
    def __init__(self):
        self.writes, self.breaks = 0, []

    def write(self, b):
        self.writes += 1

    @property
    def break_condition(self):
        return self.breaks[-1] if self.breaks else False

    @break_condition.setter
    def break_condition(self, v):
        self.breaks.append(v)

    def close(self):
        pass


def test_emulator_pauses_on_pre_power_hook_until_dut_back():
    ser = _Ser()
    powered = {"on": True}
    emu = Pms5003Emulator("/dev/null", period_s=0.01, serial_factory=lambda: ser,
                          is_dut_powered=lambda: powered["on"], min_pause_s=0.05, stable_s=0.05)
    emu.start()
    try:
        time.sleep(0.05)
        powered["on"] = False
        emu.pause()                      # Brent's pre-power hook fires
        assert ser.breaks == [True]      # TX held low
        n = ser.writes
        time.sleep(0.3)
        assert ser.writes == n           # silent while the DUT is off
        powered["on"] = True
        deadline = time.monotonic() + 2
        while ser.writes == n and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ser.writes > n and ser.breaks[-1] is False
    finally:
        emu.stop()

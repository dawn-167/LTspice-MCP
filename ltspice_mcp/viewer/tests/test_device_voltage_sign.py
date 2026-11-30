#!/usr/bin/env python3
"""Regression for voltage-source differential sign in generated viewer data."""
from __future__ import annotations

import unittest

from ltspice_mcp.viewer.build import _add_device_voltages


class DeviceVoltageSignTest(unittest.TestCase):
    def test_voltage_source_uses_p_minus_n_not_pin_order(self):
        waves = {
            "t": [0.0, 1.0],
            "signals": {"V(N1)": [3.3, 0.0], "V(0)": [0.0, 0.0]},
        }
        symbols = [{
            "ref": "Vpwm",
            "symbol": "voltage",
            "pins": [
                {"name": "N", "net": "0"},
                {"name": "P", "net": "N1"},
            ],
        }]
        signals = []
        out = _add_device_voltages(signals, waves, symbols)

        self.assertEqual(waves["signals"]["V(Vpwm)"], [3.3, 0.0])
        self.assertEqual(out[-1]["name"], "V(Vpwm)")
        self.assertEqual(out[-1]["pins"], ["N1", "0"])


if __name__ == "__main__":
    unittest.main()

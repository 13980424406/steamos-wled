# SPDX-License-Identifier: GPL-2.0+
import subprocess
import unittest

from windows.bridge import win_state


class TestTemperatureParsing(unittest.TestCase):
    def test_plain_values_are_filtered_to_a_sane_range(self):
        readings = win_state.parse_temperature_output("42.5\n-100\n60\n999")
        self.assertEqual(readings, [42.5, 60.0])

    def test_acpi_tenths_of_kelvin_are_converted(self):
        readings = win_state.parse_temperature_output("3031", kelvin_tenths=True)
        self.assertAlmostEqual(readings[0], 29.95, places=2)

    def test_cpu_reader_uses_the_first_provider_with_values(self):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            if "LibreHardwareMonitor" in command[-1]:
                return subprocess.CompletedProcess(command, 0, "45\n50\n", "")
            if "MSAcpi" in command[-1]:
                return subprocess.CompletedProcess(command, 0, "3031\n", "")
            raise AssertionError("unexpected command")

        self.assertEqual(win_state.read_cpu_temperature(run=run), 50.0)
        self.assertEqual(len(calls), 1)

    def test_cpu_reader_returns_none_without_providers(self):
        def run(command, **kwargs):
            return subprocess.CompletedProcess(command, 1, "", "missing")

        self.assertIsNone(win_state.read_cpu_temperature(run=run))

    def test_combined_reader_keeps_the_hottest_sensor(self):
        def run(command, **kwargs):
            if "nvidia-smi" in command:
                return subprocess.CompletedProcess(command, 0, "55\n", "")
            if "LibreHardwareMonitor" in command[-1]:
                return subprocess.CompletedProcess(command, 0, "70\n", "")
            return subprocess.CompletedProcess(command, 0, "", "")

        self.assertEqual(win_state.read_windows_temperature(run=run), 70.0)


if __name__ == "__main__":
    unittest.main()

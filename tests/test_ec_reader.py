"""Unit tests for Embedded Controller (EC) battery telemetry and sudo fallback."""

import struct
import unittest
from unittest.mock import MagicMock

from lenovo_conservation.battery_monitor import BatteryMonitor
from lenovo_conservation.ec_reader import parse_ec_bytes
from lenovo_conservation.hardware_detection import HardwareDetector
from tests.mock_sysfs import MockSysfs


def _pack_sbs_date(day: int, month: int, year: int) -> int:
    return ((year - 1980) << 9) | (month << 5) | day


def _make_ideapad_ec_dump() -> bytes:
    buf = bytearray(256)
    buf[0x8F:0x92] = b"LGC"
    buf[0xD7] = 25
    buf[0xCE] = 60
    struct.pack_into("<H", buf, 0xCF, 209)
    struct.pack_into("<H", buf, 0xC6, 8249)
    struct.pack_into("<H", buf, 0xCA, 3500)   # 3500 * 10 / 1000 = 35.0 Wh
    struct.pack_into("<H", buf, 0xCC, 3140)   # 3140 * 10 / 1000 = 31.4 Wh
    struct.pack_into("<H", buf, 0xF4, _pack_sbs_date(24, 3, 2022))
    struct.pack_into("<H", buf, 0x4C, _pack_sbs_date(23, 7, 2025))
    return bytes(buf)


class TestECReader(unittest.TestCase):
    """Tests for EC byte decoding and BatteryMonitor enrichment."""

    def setUp(self):
        self.mock = MockSysfs()
        self.mock.setup_dmi(vendor="LENOVO", product_name="81D2", product_version="Lenovo ideapad 330-15ARR")
        self.mock.setup_battery("BAT0", capacity=60, status="Not charging")
        self.mock.write_file("/sys/class/power_supply/BAT0/energy_full", "31400000")
        self.mock.write_file("/sys/class/power_supply/BAT0/energy_full_design", "35000000")
        self.mock.write_file("/sys/class/power_supply/BAT0/voltage_now", "8250000")
        self.mock.write_file("/sys/class/power_supply/BAT0/cycle_count", "0")
        self.mock.setup_ac_adapter("ADP0", online=1)
        self.detector = HardwareDetector(sys_root=self.mock.sys_dir, proc_root=self.mock.proc_dir)

    def tearDown(self):
        self.mock.cleanup()

    def test_parse_ideapad_ec_bytes(self):
        """Verify exact decoding of IdeaPad 330-15ARR EC telemetry registers."""
        ec = parse_ec_bytes(_make_ideapad_ec_dump())
        self.assertIsNotNone(ec)
        self.assertEqual(ec.manufacturer, "LGC")
        self.assertEqual(ec.temperature_c, 25.0)
        self.assertEqual(ec.capacity, 60)
        self.assertEqual(ec.cycle_count, 209)
        self.assertEqual(ec.voltage_mv, 8249)
        self.assertEqual(ec.design_capacity_wh, 35.0)
        self.assertEqual(ec.full_capacity_wh, 31.4)
        self.assertEqual(ec.manufacture_date, "24/03/2022")
        self.assertEqual(ec.first_use_date, "23/07/2025")

    def test_parse_ec_bytes_invalid_returns_none(self):
        """All-zero or short EC buffers are rejected safely."""
        self.assertIsNone(parse_ec_bytes(b""))
        self.assertIsNone(parse_ec_bytes(bytes(256)))

    def test_battery_monitor_enriches_only_when_sudo_active(self):
        """Without sudo EC active, EC fields stay missing; with sudo active, they populate."""
        helper = MagicMock()
        helper.is_sudo_ec_active = False
        monitor = BatteryMonitor(detector=self.detector, privileged_helper=helper)

        snap_no_sudo = monitor.get_snapshot()
        self.assertFalse(snap_no_sudo.sudo_access_active)
        bat = snap_no_sudo.primary_battery
        self.assertIsNone(bat.temperature_c)
        self.assertEqual(bat.cycle_count, 0)
        self.assertIsNone(bat.manufacture_date)
        self.assertIsNone(bat.first_use_date)

        # Enable sudo EC
        helper.is_sudo_ec_active = True
        helper.read_ec_bytes.return_value = (_make_ideapad_ec_dump(), "")
        snap_sudo = monitor.get_snapshot()
        self.assertTrue(snap_sudo.sudo_access_active)
        bat_sudo = snap_sudo.primary_battery
        self.assertEqual(bat_sudo.temperature_c, 25.0)
        self.assertEqual(bat_sudo.cycle_count, 209)
        self.assertEqual(bat_sudo.voltage_v, 8.249)
        self.assertEqual(bat_sudo.manufacture_date, "24/03/2022")
        self.assertEqual(bat_sudo.first_use_date, "23/07/2025")


if __name__ == "__main__":
    unittest.main()

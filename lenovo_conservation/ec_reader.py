"""Embedded Controller (EC) battery telemetry reader for Lenovo laptops.

Reads battery details exposed via the Linux ``ec_sys`` debugfs interface
(``/sys/kernel/debug/ec/ec0/io``), such as temperature, cycle count,
millivolt-precision voltage, manufacture date, and first use date.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("lenovo_conservation.ec_reader")

EC_IO_PATH = "/sys/kernel/debug/ec/ec0/io"
EC_READ_SIZE = 256


@dataclass
class ECBatteryData:
    """Decoded battery attributes from Lenovo Embedded Controller registers."""

    manufacturer: Optional[str] = None
    temperature_c: Optional[float] = None
    capacity: Optional[int] = None
    cycle_count: Optional[int] = None
    voltage_mv: Optional[int] = None
    design_capacity_wh: Optional[float] = None
    full_capacity_wh: Optional[float] = None
    manufacture_date: Optional[str] = None
    first_use_date: Optional[str] = None


def _read_u16_le(data: bytes, offset: int) -> int:
    return data[offset] | (data[offset + 1] << 8)


def _decode_sbs_date(val: int) -> Optional[str]:
    """Decode Smart Battery Data Specification 16-bit packed date (DD/MM/YYYY)."""
    if val <= 0:
        return None
    day = val & 0x1F
    month = (val >> 5) & 0x0F
    year = (val >> 9) + 1980
    if not (1 <= day <= 31 and 1 <= month <= 12 and 2000 <= year <= 2099):
        return None
    return f"{day:02d}/{month:02d}/{year:04d}"


def parse_ec_bytes(data: bytes) -> Optional[ECBatteryData]:
    """Parse 256-byte Lenovo EC dump into validated ECBatteryData."""
    if not data or len(data) < 0xF6:
        return None

    raw_mfg = data[0x8F:0x92].decode("ascii", errors="ignore").strip("\x00 ")
    manufacturer = raw_mfg if raw_mfg and raw_mfg.isalnum() else None

    raw_temp = data[0xD7]
    temperature_c = float(raw_temp) if 0 < raw_temp < 100 else None

    raw_cap = data[0xCE]
    capacity = raw_cap if 0 <= raw_cap <= 100 else None

    raw_cycles = _read_u16_le(data, 0xCF)
    cycle_count = raw_cycles if 0 < raw_cycles < 10000 else None

    raw_mv = _read_u16_le(data, 0xC6)
    voltage_mv = raw_mv if 3000 <= raw_mv <= 25000 else None

    raw_design = _read_u16_le(data, 0xCA)
    design_wh = round(raw_design * 10 / 1000.0, 2)
    design_capacity_wh = design_wh if 1.0 <= design_wh <= 200.0 else None

    raw_full = _read_u16_le(data, 0xCC)
    full_wh = round(raw_full * 10 / 1000.0, 2)
    full_capacity_wh = full_wh if 1.0 <= full_wh <= 200.0 else None

    manufacture_date = _decode_sbs_date(_read_u16_le(data, 0xF4))
    first_use_date = _decode_sbs_date(_read_u16_le(data, 0x4C))

    if not any([
        manufacturer,
        temperature_c is not None,
        cycle_count is not None,
        voltage_mv is not None,
        manufacture_date,
        first_use_date,
    ]):
        return None

    return ECBatteryData(
        manufacturer=manufacturer,
        temperature_c=temperature_c,
        capacity=capacity,
        cycle_count=cycle_count,
        voltage_mv=voltage_mv,
        design_capacity_wh=design_capacity_wh,
        full_capacity_wh=full_capacity_wh,
        manufacture_date=manufacture_date,
        first_use_date=first_use_date,
    )


def _find_modprobe() -> Optional[str]:
    """Locate modprobe binary across standard and sbin paths."""
    found = shutil.which("modprobe")
    if found:
        return found
    for cand in ("/usr/sbin/modprobe", "/sbin/modprobe", "/usr/bin/modprobe", "/bin/modprobe"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def ensure_ec_sys_loaded() -> tuple[bool, str]:
    """Ensure the ec_sys kernel module is loaded so /sys/kernel/debug/ec/ec0/io exists."""
    if os.path.exists(EC_IO_PATH):
        return True, ""

    if os.geteuid() != 0:
        return False, "Root privileges required to load ec_sys and read EC."

    modprobe_bin = _find_modprobe()
    if not modprobe_bin:
        return False, "modprobe command not found to load ec_sys."

    try:
        res = subprocess.run(
            [modprobe_bin, "ec_sys"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip()
            return False, f"Failed to load ec_sys module: {err or 'unknown error'}"
    except Exception as e:
        return False, f"Failed to execute modprobe ec_sys: {e}"

    if not os.path.exists(EC_IO_PATH):
        return False, f"EC debugfs node not exposed at {EC_IO_PATH} after loading ec_sys."

    return True, ""


def read_ec_bytes_direct(ec_path: str = EC_IO_PATH) -> tuple[Optional[bytes], str]:
    """Load ec_sys if needed (as root) and read 256 bytes from the EC."""
    if ec_path == EC_IO_PATH and not os.path.exists(ec_path):
        ok, err = ensure_ec_sys_loaded()
        if not ok:
            return None, err

    try:
        with open(ec_path, "rb") as f:
            data = f.read(EC_READ_SIZE)
        if len(data) < 0xF6:
            return None, f"Incomplete EC read ({len(data)} bytes)."
        return data, ""
    except PermissionError:
        return None, f"Permission denied reading '{ec_path}'. Sudo access needed."
    except OSError as e:
        return None, f"Failed to read EC '{ec_path}': {e}"

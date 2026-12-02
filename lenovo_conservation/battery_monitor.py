"""Battery and AC power monitor module for Lenovo Conservation.

Combines Linux kernel uevent netlink notifications with an intelligent,
adaptive polling timer fallback. Dispatches updates to registered callbacks.
"""

from __future__ import annotations

import logging
import os
import socket
import select
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional

from lenovo_conservation.ec_reader import ECBatteryData, parse_ec_bytes
from lenovo_conservation.hardware_detection import (
    ACAdapterInfo,
    BatteryInfo,
    HardwareDetector,
)

logger = logging.getLogger("lenovo_conservation.monitor")


def _enrich_battery_from_ec(bat: BatteryInfo, ec: ECBatteryData) -> None:
    """Supplement missing sysfs battery attributes using validated EC register data."""
    if (
        bat.design_capacity_wh
        and ec.design_capacity_wh
        and abs(bat.design_capacity_wh - ec.design_capacity_wh) > max(5.0, bat.design_capacity_wh * 0.25)
    ):
        return

    if bat.temperature_c is None and ec.temperature_c is not None:
        bat.temperature_c = ec.temperature_c
        bat.temperature_source = "Embedded Controller (ec_sys)"

    if (bat.cycle_count is None or bat.cycle_count == 0) and ec.cycle_count is not None:
        bat.cycle_count = ec.cycle_count

    if ec.voltage_mv is not None:
        ec_uv = ec.voltage_mv * 1000
        if bat.voltage_now is None or abs(bat.voltage_now - ec_uv) <= max(500_000, int(bat.voltage_now * 0.05)):
            bat.voltage_now = ec_uv

    if bat.energy_full_design is None and ec.design_capacity_wh is not None:
        bat.energy_full_design = int(round(ec.design_capacity_wh * 1_000_000))

    if bat.energy_full is None and ec.full_capacity_wh is not None:
        bat.energy_full = int(round(ec.full_capacity_wh * 1_000_000))

    if (not bat.manufacturer or bat.manufacturer == "Unknown") and ec.manufacturer:
        bat.manufacturer = ec.manufacturer

    if bat.manufacture_date is None and ec.manufacture_date:
        bat.manufacture_date = ec.manufacture_date

    if bat.first_use_date is None and ec.first_use_date:
        bat.first_use_date = ec.first_use_date


@dataclass
class PowerSupplySnapshot:
    """Current snapshot of power supplies and battery status."""
    timestamp: float
    ac_online: bool
    batteries: List[BatteryInfo]
    ac_adapters: List[ACAdapterInfo]
    sudo_access_active: bool = False

    @property
    def primary_battery(self) -> Optional[BatteryInfo]:
        for b in self.batteries:
            if b.present:
                return b
        return self.batteries[0] if self.batteries else None

    @property
    def capacity(self) -> int:
        primary = self.primary_battery
        return primary.capacity if primary else 0

    @property
    def status(self) -> str:
        primary = self.primary_battery
        return primary.status if primary else "Unknown"


class BatteryMonitor:
    """Monitors battery and AC state with uevent listener and adaptive polling."""

    def __init__(
        self,
        detector: Optional[HardwareDetector] = None,
        poll_interval_ac: float = 10.0,
        poll_interval_bat: float = 30.0,
        privileged_helper=None,
    ):
        self.detector = detector or HardwareDetector()
        self.poll_interval_ac = poll_interval_ac
        self.poll_interval_bat = poll_interval_bat
        self.helper = privileged_helper

        self._callbacks: List[Callable[[PowerSupplySnapshot], None]] = []
        self._running = False
        self._poll_thread: Optional[threading.Thread] = None
        self._uevent_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._last_snapshot: Optional[PowerSupplySnapshot] = None
        self._lock = threading.Lock()

    def add_callback(self, cb: Callable[[PowerSupplySnapshot], None]) -> None:
        """Register a callback for power supply changes."""
        with self._lock:
            if cb not in self._callbacks:
                self._callbacks.append(cb)

    def remove_callback(self, cb: Callable[[PowerSupplySnapshot], None]) -> None:
        """Unregister a callback."""
        with self._lock:
            if cb in self._callbacks:
                self._callbacks.remove(cb)

    @property
    def is_sudo_ec_active(self) -> bool:
        """Return True if running with elevated EC access."""
        return bool(self.helper and self.helper.is_sudo_ec_active)

    def enable_sudo_ec(self) -> tuple[bool, str]:
        """Enable elevated EC access via privileged helper."""
        if not self.helper:
            return False, "Privileged helper is not configured."
        return self.helper.enable_sudo_ec()

    def disable_sudo_ec(self) -> None:
        """Disable elevated EC access and close helper bridge."""
        if self.helper:
            self.helper.disable_sudo_ec()

    def get_snapshot(self) -> PowerSupplySnapshot:
        """Read current battery and AC state immediately."""
        bats, acs = self.detector.scan_power_supplies()
        ac_online = any(ac.online for ac in acs)
        sudo_active = self.is_sudo_ec_active

        if sudo_active and bats:
            raw_ec, err = self.helper.read_ec_bytes()
            if raw_ec is not None:
                ec_data = parse_ec_bytes(raw_ec)
                if ec_data is not None:
                    primary = next((b for b in bats if b.present), bats[0])
                    _enrich_battery_from_ec(primary, ec_data)
            elif err:
                logger.debug("Elevated EC read returned: %s", err)
                sudo_active = self.is_sudo_ec_active

        snapshot = PowerSupplySnapshot(
            timestamp=time.time(),
            ac_online=ac_online,
            batteries=bats,
            ac_adapters=acs,
            sudo_access_active=sudo_active,
        )
        with self._lock:
            self._last_snapshot = snapshot
        return snapshot

    def start(self) -> None:
        """Start the background monitor threads."""
        if self._running:
            return

        self._running = True
        self._stop_event.clear()

        # Start adaptive polling thread
        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            name="LenovoBatteryPollThread",
            daemon=True,
        )
        self._poll_thread.start()

        # Attempt to start uevent listener thread
        self._uevent_thread = threading.Thread(
            target=self._uevent_loop,
            name="LenovoUeventThread",
            daemon=True,
        )
        self._uevent_thread.start()

        logger.info("BatteryMonitor started (poll_ac=%ss, poll_bat=%ss)", self.poll_interval_ac, self.poll_interval_bat)

    def stop(self) -> None:
        """Stop background monitor threads."""
        if not self._running:
            return

        self._running = False
        self._stop_event.set()

        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=2.0)
        if self._uevent_thread and self._uevent_thread.is_alive():
            self._uevent_thread.join(timeout=1.0)

        logger.info("BatteryMonitor stopped.")

    def _notify(self, snapshot: PowerSupplySnapshot) -> None:
        """Dispatch snapshot to all registered callbacks."""
        with self._lock:
            callbacks = list(self._callbacks)
        for cb in callbacks:
            try:
                cb(snapshot)
            except Exception as e:
                logger.exception("Error in BatteryMonitor callback: %s", e)

    def _poll_loop(self) -> None:
        """Adaptive polling loop."""
        # Initial check
        snapshot = self.get_snapshot()
        self._notify(snapshot)

        while not self._stop_event.is_set():
            # Adaptive sleep duration based on AC state and capacity
            interval = self.poll_interval_ac if snapshot.ac_online else self.poll_interval_bat

            # Wake up if stop requested
            if self._stop_event.wait(timeout=interval):
                break

            new_snapshot = self.get_snapshot()
            # Notify if any meaningful change occurred
            if self._has_changed(snapshot, new_snapshot):
                self._notify(new_snapshot)
            snapshot = new_snapshot

    def _uevent_loop(self) -> None:
        """Listen to kernel netlink uevents for power_supply subsystem changes."""
        netlink_sock = None
        try:
            # NETLINK_KOBJECT_UEVENT is 15
            netlink_sock = socket.socket(
                socket.AF_NETLINK,
                socket.SOCK_RAW,
                15,
            )
            # Bind with pid=0 so the kernel assigns a unique port ID even if
            # multiple monitors exist in the same process.
            netlink_sock.bind((0, 1))
            netlink_sock.setblocking(False)
        except Exception as e:
            logger.info("Netlink uevent socket not available (%s); relying on sysfs polling fallback", e)
            if netlink_sock:
                netlink_sock.close()
            return

        try:
            while not self._stop_event.is_set():
                r, _, _ = select.select([netlink_sock], [], [], 1.0)
                if not r:
                    continue

                try:
                    data = netlink_sock.recv(4096)
                    decoded = data.decode("utf-8", errors="replace")
                    if "SUBSYSTEM=power_supply" in decoded:
                        # Debounce burst uevents and drain queued messages
                        if self._stop_event.wait(timeout=0.1):
                            break
                        while True:
                            try:
                                netlink_sock.recv(4096)
                            except BlockingIOError:
                                break
                        with self._lock:
                            prev_snap = self._last_snapshot
                        snap = self.get_snapshot()
                        if self._has_changed(prev_snap, snap):
                            self._notify(snap)
                except BlockingIOError:
                    continue
                except (OSError, socket.error):
                    break
        finally:
            if netlink_sock:
                netlink_sock.close()

    def _has_changed(self, old: Optional[PowerSupplySnapshot], new: PowerSupplySnapshot) -> bool:
        """Check if AC status, battery percentage, charge status, or sudo state changed."""
        if old is None:
            return True
        if old.ac_online != new.ac_online:
            return True
        if old.capacity != new.capacity:
            return True
        if old.status != new.status:
            return True
        if old.sudo_access_active != new.sudo_access_active:
            return True
        if len(old.batteries) != len(new.batteries):
            return True
        old_bat = old.primary_battery
        new_bat = new.primary_battery
        if old_bat and new_bat:
            if (old_bat.temperature_c, old_bat.cycle_count) != (new_bat.temperature_c, new_bat.cycle_count):
                return True
        return False

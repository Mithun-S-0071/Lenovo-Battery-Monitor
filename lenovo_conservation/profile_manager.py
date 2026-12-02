"""Profile manager module for Lenovo Conservation.

Coordinates hardware detection, profile switching, background service communication,
and user preferences for desktop and CLI interfaces.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from typing import List, Optional

from lenovo_conservation.battery_monitor import BatteryMonitor, PowerSupplySnapshot
from lenovo_conservation.hardware_detection import (
    CapabilityState,
    ChargingProfile,
    HardwareCapabilities,
    HardwareDetector,
    InterfaceType,
)
from lenovo_conservation.lenovo_control import ControlResult, LenovoHardwareController
from lenovo_conservation.privileged_helper import PrivilegedHelper
from lenovo_conservation.service import (
    ControllerState,
    LenovoConservationService,
    ServicePersistentState,
    get_pid_file_path,
    get_state_file_path,
)

logger = logging.getLogger("lenovo_conservation.profile_manager")


@dataclass
class ServiceHealth:
    is_running: bool
    pid: Optional[int]
    systemd_enabled: bool
    state: ServicePersistentState


class ProfileManager:
    """High-level manager for charging profiles and system state."""

    def __init__(
        self,
        detector: Optional[HardwareDetector] = None,
        controller: Optional[LenovoHardwareController] = None,
        helper: Optional[PrivilegedHelper] = None,
    ):
        self.detector = detector or HardwareDetector()
        self.helper = helper or PrivilegedHelper()
        self.controller = controller or LenovoHardwareController(privileged_helper=self.helper)
        self.monitor = BatteryMonitor(detector=self.detector, privileged_helper=self.helper)

        self.caps: HardwareCapabilities = self.detector.detect()
        self.state_file = get_state_file_path()
        self.pid_file = get_pid_file_path()

    @property
    def is_sudo_ec_active(self) -> bool:
        """Return True if elevated EC battery telemetry access is active."""
        return self.monitor.is_sudo_ec_active

    def enable_sudo_ec(self) -> tuple[bool, str]:
        """Enable elevated EC battery telemetry via pkexec/root."""
        return self.monitor.enable_sudo_ec()

    def disable_sudo_ec(self) -> None:
        """Disable elevated EC battery telemetry."""
        self.monitor.disable_sudo_ec()

    def refresh_hardware(self) -> HardwareCapabilities:
        """Re-probe hardware interfaces and return updated capabilities."""
        self.caps = self.detector.detect()
        return self.caps

    def get_supported_profiles(self) -> List[ChargingProfile]:
        """Return the list of profiles supported by the detected hardware."""
        return list(self.caps.supported_profiles)

    def get_persistent_state(self) -> ServicePersistentState:
        """Read current persisted profile and controller state from disk."""
        if os.path.isfile(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return ServicePersistentState(**data)
            except Exception as e:
                logger.warning("Error reading state file: %s", e)
        return ServicePersistentState()

    def get_active_profile(self) -> ChargingProfile:
        """Determine active profile from persistent state or live hardware."""
        state = self.get_persistent_state()
        try:
            return ChargingProfile(state.active_profile)
        except ValueError:
            pass

        # Fallback to inspecting current hardware state
        if self.caps.interface_type == InterfaceType.IDEAPAD_CONSERVATION:
            if self.caps.interface_path:
                val = self.controller.get_conservation_mode(self.caps.interface_path)
                if val == 1:
                    if self.caps.state == CapabilityState.CONSERVATION_80:
                        return ChargingProfile.CONSERVATION_80
                    return ChargingProfile.CONSERVATION_60
        return ChargingProfile.FULL_CHARGE

    def get_service_health(self) -> ServiceHealth:
        """Inspect background service PID and systemd unit status."""
        is_running = False
        pid: Optional[int] = None

        if os.path.isfile(self.pid_file):
            try:
                with open(self.pid_file, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                if content:
                    candidate_pid = int(content)
                    # Check if process is alive and matches lenovo_conservation
                    os.kill(candidate_pid, 0)
                    cmdline_path = f"/proc/{candidate_pid}/cmdline"
                    pid_matches = True
                    if os.path.isfile(cmdline_path):
                        with open(cmdline_path, "r", encoding="utf-8", errors="replace") as cf:
                            cmdline = cf.read().replace("\x00", " ")
                        pid_matches = (
                            "lenovo_conservation" in cmdline
                            or "lenovo-conservation" in cmdline
                        )
                    if pid_matches:
                        is_running = True
                        pid = candidate_pid
            except (OSError, ValueError):
                pass

        # Check systemd status if systemctl exists (prefer --user for non-root)
        systemd_enabled = False
        systemctl_bin = shutil.which("systemctl")
        if systemctl_bin:
            unit_cmds = (
                [[systemctl_bin, "--user"], [systemctl_bin]]
                if os.geteuid() != 0
                else [[systemctl_bin]]
            )
            for base_cmd in unit_cmds:
                try:
                    res = subprocess.run(
                        [*base_cmd, "is-enabled", "lenovo-conservation.service"],
                        capture_output=True,
                        text=True,
                        timeout=2,
                    )
                    if res.returncode == 0:
                        systemd_enabled = True
                    if not is_running:
                        active_res = subprocess.run(
                            [*base_cmd, "is-active", "lenovo-conservation.service"],
                            capture_output=True,
                            text=True,
                            timeout=2,
                        )
                        if active_res.stdout.strip() == "active":
                            is_running = True
                    if systemd_enabled or is_running:
                        break
                except Exception:
                    pass

        state = self.get_persistent_state()
        return ServiceHealth(
            is_running=is_running,
            pid=pid,
            systemd_enabled=systemd_enabled,
            state=state,
        )

    def notify_daemon_reload(self) -> None:
        """Signal a running background daemon to reload state.json immediately."""
        health = self.get_service_health()
        if health.is_running and health.pid and hasattr(signal, "SIGHUP"):
            try:
                os.kill(health.pid, signal.SIGHUP)
            except OSError:
                pass

    def apply_profile(self, profile: ChargingProfile) -> ControlResult:
        """Apply the requested charging profile to hardware and service."""
        # Check if supported
        if profile not in self.caps.supported_profiles and profile != ChargingProfile.FULL_CHARGE:
            return ControlResult(
                success=False,
                message=(
                    f"Profile '{profile.value}' is not supported on this device "
                    f"({self.caps.state.value})."
                ),
            )

        # Use LenovoConservationService to apply and persist
        service = LenovoConservationService(
            state_file=self.state_file,
            pid_file=self.pid_file,
            detector=self.detector,
            controller=self.controller,
            helper=self.helper,
        )
        res = service.set_active_profile(profile)

        if res.success:
            if profile == ChargingProfile.SMART_80:
                if self.get_service_health().is_running:
                    self.notify_daemon_reload()
                else:
                    self.ensure_background_service_running()
            else:
                self.notify_daemon_reload()

        return res

    def ensure_background_service_running(self) -> bool:
        """Start the background service daemon if not already running."""
        health = self.get_service_health()
        if health.is_running:
            return True

        # Check if systemd unit is available and try systemctl
        systemctl_bin = shutil.which("systemctl")
        if systemctl_bin:
            start_cmd = (
                [systemctl_bin, "--user", "start", "lenovo-conservation.service"]
                if os.geteuid() != 0
                else [systemctl_bin, "start", "lenovo-conservation.service"]
            )
            try:
                subprocess.run(start_cmd, capture_output=True, timeout=5)
                if self.get_service_health().is_running:
                    return True
            except Exception:
                pass

        # Fallback to spawning daemon process in background
        daemon_bin = shutil.which("lenovo-conservation-daemon")
        if not daemon_bin:
            daemon_bin = os.path.abspath(
                os.path.join(os.path.dirname(__file__), "..", "bin", "lenovo-conservation-daemon")
            )

        try:
            if os.path.isfile(daemon_bin) and os.access(daemon_bin, os.X_OK):
                subprocess.Popen(
                    [daemon_bin, "--daemon"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True

            env = os.environ.copy()
            proj_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
            existing_pythonpath = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{proj_root}:{existing_pythonpath}" if existing_pythonpath else proj_root
            subprocess.Popen(
                [sys.executable, "-m", "lenovo_conservation.service", "--daemon"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
            return True
        except Exception as e:
            logger.error("Failed to spawn background daemon: %s", e)
        return False

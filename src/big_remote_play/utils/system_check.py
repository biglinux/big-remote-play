"""
System component verification
"""

import os
import re
import subprocess

from big_remote_play.utils.flatpak_host import host_which
from big_remote_play.utils.i18n import _


class SystemCheck:
    """System component checker"""

    def __init__(self):
        pass

    def flatpak_app_id(self, keyword: str) -> str | None:
        """First installed Flatpak app id whose id contains `keyword`, or None.

        Lets us recognise (and later run via `flatpak run`) a VPN tool the user
        already installed as a Flatpak, without hardcoding a guessed app id."""
        if host_which("flatpak") is None:
            return None
        try:
            r = subprocess.run(
                ["flatpak", "list", "--app", "--columns=application"],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if r.returncode == 0:
                key = keyword.lower()
                for line in r.stdout.splitlines():
                    app = line.strip()
                    if key in app.lower():
                        return app
        except (OSError, subprocess.SubprocessError):
            pass
        return None

    def tailscale_cmd(self) -> list[str]:
        """Argv prefix to invoke the tailscale CLI (native or Flatpak)."""
        if host_which("tailscale") is not None:
            return ["tailscale"]
        fid = self.flatpak_app_id("tailscale")
        if fid is not None:
            return ["flatpak", "run", "--command=tailscale", fid]
        return ["tailscale"]

    def has_sunshine(self) -> bool:
        """Sunshine as Big Remote Play starts it: a native executable."""
        from big_remote_play.utils.dependencies import COMPONENTS, find_executable

        return find_executable(COMPONENTS["sunshine"].executables) is not None

    def has_moonlight(self) -> bool:
        """Moonlight under either of its executable names, or as a Flatpak."""
        from big_remote_play.guest.moonlight_client import moonlight_command
        from big_remote_play.utils.dependencies import COMPONENTS, find_executable

        return find_executable(COMPONENTS["moonlight"].executables) is not None or moonlight_command() is not None

    def zerotier_cmd(self) -> list[str]:
        """Argv prefix to invoke the ZeroTier CLI (native or Flatpak)."""
        if host_which("zerotier-cli") is not None:
            return ["zerotier-cli"]
        fid = self.flatpak_app_id("zerotier")
        if fid is not None:
            return ["flatpak", "run", "--command=zerotier-cli", fid]
        return ["zerotier-cli"]

    def has_zerotier(self) -> bool:
        """Checks if ZeroTier is installed (native or Flatpak)"""
        return host_which("zerotier-cli") is not None or self.flatpak_app_id("zerotier") is not None

    def has_tailscale(self) -> bool:
        """Checks if Tailscale is installed (native or Flatpak)"""
        return host_which("tailscale") is not None or self.flatpak_app_id("tailscale") is not None

    def is_sunshine_running(self) -> bool:
        """Checks if Sunshine process is running"""
        try:
            result = subprocess.run(["pgrep", "-u", str(os.getuid()), "-x", "sunshine"], capture_output=True, timeout=2, check=False)
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def is_tailscale_running(self) -> bool:
        """Checks if Tailscale daemon is running"""
        try:
            return subprocess.run(["systemctl", "is-active", "--quiet", "tailscaled"], check=False, timeout=5).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def is_zerotier_running(self) -> bool:
        """Checks if ZeroTier daemon is running"""
        try:
            return subprocess.run(["systemctl", "is-active", "--quiet", "zerotier-one"], check=False, timeout=5).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def is_moonlight_running(self) -> bool:
        """Checks if Moonlight process is running (ignores zombies)"""
        try:
            for process_name in ["moonlight", "moonlight-qt"]:
                # Get PIDs
                result = subprocess.run(
                    ["pgrep", "-u", str(os.getuid()), "-x", process_name],
                    check=False,
                    capture_output=True,
                    text=True,  # Important to read output as text
                    timeout=2,
                )

                if result.returncode == 0 and result.stdout:
                    pids = result.stdout.strip().split()
                    for pid in pids:
                        # Check process state
                        try:
                            state_check = subprocess.run(["ps", "-o", "state=", "-p", pid], check=False, capture_output=True, text=True, timeout=1)
                            if state_check.returncode == 0:
                                state = state_check.stdout.strip()
                                # If state is not Z (Zombie) or T (Stopped), consider running
                                if state and state not in ["Z", "T", "Z+"]:
                                    return True
                        except (OSError, subprocess.SubprocessError):
                            continue

            return False
        except (OSError, subprocess.SubprocessError):
            return False

    def check_sunshine_runtime(self) -> tuple[bool, str]:
        """Verify that the installed Sunshine binary can start far enough to print its version."""
        if not self.has_sunshine():
            return False, _("Sunshine executable not found")
        try:
            result = subprocess.run(["sunshine", "--version"], check=False, capture_output=True, text=True, timeout=5)
            detail = (result.stdout or result.stderr or "").strip()
            if result.returncode == 0:
                version = re.search(r"Sunshine version: *(\S+)", detail)  # among the lines of its log
                if version is not None:
                    detail = version[1]
                return True, detail or _("Sunshine runtime is available")
            return False, detail or _("Sunshine failed to report its version")
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)

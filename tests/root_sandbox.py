"""Run the scripts that pkexec starts as root, without root and away from this computer.

``bwrap`` gives the script its own /etc and /var, no network, and a /usr/bin
that holds only the stand-ins below and the plain text and file tools: a
package manager, a service manager or a firewall of the developer's cannot be
reached, not even by an absolute path. The caller appears as root there.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "usr/share/big-remote-play/scripts"

_TOOLS = (
    ["awk", "bash", "cat", "chmod", "cp", "cut", "env", "envsubst", "find", "flock", "gettext", "gettext.sh", "grep", "head", "jq", "mkdir", "mktemp", "paste", "ps", "readlink", "rm", "sed", "seq", "sh", "sort", "tail", "touch", "tr"]
)  # fmt: skip

# Every stand-in writes its command to /state/log and fails when that command is a line of /state/fail.
_RECORD = """#!/usr/bin/bash
line="${0##*/} $*"
[ -z "${RUN_AS-}" ] || line="$RUN_AS: $line"
printf '%s\\n' "$line" >>/state/log
if [ -f /state/fail ] && /usr/bin/grep -qxF -- "$line" /state/fail; then exit 1; fi
"""
_STAND_INS = {
    # A unit is enabled or active when /state/enabled-UNIT or /state/active-UNIT exists,
    # and its package is not installed when /state/unknown-UNIT does.
    "systemctl": """
now="" words=()
for word in "$@"; do case "$word" in --now) now=1 ;; -*) ;; *) words+=("${word%.service}") ;; esac; done
if [ "${words[*]:0:2}" = "show LoadState" ]; then
    [ -e "/state/unknown-${words[2]}" ] && echo not-found || echo loaded
    exit
fi
for unit in "${words[@]:1}"; do
    [ ! -e "/state/unknown-$unit" ] || exit 5
    case "${words[0]}" in
    is-enabled) [ -e "/state/enabled-$unit" ] || exit 1 ;;
    is-active) [ -e "/state/active-$unit" ] || exit 3 ;;
    enable) /usr/bin/touch "/state/enabled-$unit"; [ -z "$now" ] || /usr/bin/touch "/state/active-$unit" ;;
    disable) /usr/bin/rm -f "/state/enabled-$unit"; [ -z "$now" ] || /usr/bin/rm -f "/state/active-$unit" ;;
    restart | reload-or-restart) /usr/bin/touch "/state/active-$unit" ;;
    stop) /usr/bin/rm -f "/state/active-$unit" ;;
    show) echo 0; exit ;;
    esac
done
""",
    # /state/listening holds "PORT PROGRAM PID" lines, or only the PORT when the owner cannot be told.
    "ss": """
port="${line##*:}" port="${port%% *}"
[ ! -f /state/listening ] || while read -r number program pid; do
    [ "$number" = "$port" ] || continue
    [ -z "$program" ] || program="users:((\\"$program\\",pid=$pid,fd=6))"
    echo "LISTEN 0 511 0.0.0.0:$number 0.0.0.0:* $program"
done </state/listening
""",
    "curl": "",
    "sleep": "",
    "headscale": "",
    "caddy": "",
    "runuser": '[ "$1 $3" = "-u --" ] || exit 1\nexport RUN_AS="$2"\nshift 3\nexec "$@"\n',
    # Only one account exists in here: a change of owner is recorded, not made.
    "chown": "",
    "mv": 'exec /host-bin/mv "$@"\n',
    "ufw": """
case "$*" in
status) echo "Status: active" ;;
"show added") [ ! -f /state/ufw ] || while read -r rule; do echo "ufw $rule"; done </state/ufw ;;
"delete allow "* | "allow "*)
    # A new rule takes the place of the one for the same port, whatever that one did.
    [ ! -f /state/ufw ] || rules="$(/usr/bin/grep -vE "^[a-z]+ (log |log-all )?${!#}( |$)" /state/ufw)"
    [ "$1" = delete ] || rules+=$'\\n'"$*"
    printf '%s\\n' "${rules-}" >/state/ufw
    ;;
esac
""",
    # /state/permanent and /state/running hold the services and ports allowed in the zone public;
    # another zone, or another default one named in /state/zone, has files that end in its name.
    # /state/zones holds the zones that exist.
    "firewall-cmd": """
[ -e /state/active-firewalld ] || exit 252
default=public
[ ! -f /state/zone ] || read -r default </state/zone
file=/state/running zone="$default"
for word in "$@"; do
    case "$word" in
    --permanent) file=/state/permanent ;;
    --zone=*) zone="${word#--zone=}" ;;
    --get-default-zone) echo "$default" ;;
    --get-zones) /usr/bin/cat /state/zones ;;
    esac
done
/usr/bin/grep -qw -- "$zone" /state/zones || exit 112
[ "$zone" = public ] || file+="-$zone"
for word in "$@"; do
    case "$word" in
    --reload) /usr/bin/cat /state/permanent >/state/running ;;
    --add-*) echo "${word#--add-}" >>"$file" ;;
    --remove-*) kept="$(/usr/bin/grep -vxF "${word#--remove-}" "$file")"; printf '%s\\n' "$kept" >"$file" ;;
    --query-*) /usr/bin/grep -qxF "${word#--query-}" "$file" 2>/dev/null || exit 1 ;;
    esac
done
""",
    # For a zone it calls the option --remove-service-from-zone, unlike firewall-cmd.
    "firewall-offline-cmd": """
if [ "$*" = --get-zones ]; then /usr/bin/cat /state/zones; exit; fi
/usr/bin/grep -qw public /state/zones || exit 112
[ "$1 $2 ${3%=*}" = "--quiet --zone=public --remove-service-from-zone" ] || exit 2
kept="$(/usr/bin/grep -vxF "service=${3#*=}" /state/permanent)"
printf '%s\\n' "$kept" >/state/permanent
""",
    "iptables": '[ "$1" != -C ] || exit 1\n',
    # /state/repository holds the "NAME PROVIDER" pairs this system can install.
    "pacman": """
[ "$1" = -Sp ] || exit 0
while read -r name provider; do
    [ "$name" != "${!#}" ] || { echo "$provider"; exit 0; }
done </state/repository
echo "error: target not found: ${!#}" >&2
exit 1
""",
}


# In the locale of a language [a-z] also matches é, and [0-9] matches ² and ٣.
LANGUAGES = [name for name in subprocess.run(["locale", "-a"], capture_output=True, text=True, timeout=10, check=False).stdout.split() if name.endswith(".utf8") and not name.startswith("C.")]


def _unavailable() -> str:
    if shutil.which("bwrap") is None:
        return "bwrap is not installed"
    probe = subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/", "/", "true"], capture_output=True, text=True, timeout=10, check=False)
    return f"bwrap cannot make a sandbox here: {probe.stderr.strip()}" if probe.returncode else ""


_REASON = _unavailable()
needs_sandbox = pytest.mark.skipif(bool(_REASON), reason=_REASON)


class RootSandbox:
    """A computer for one script: ``etc``, ``var``, ``runtime`` (/run) and the stand-ins' ``state`` are plain folders."""

    def __init__(self, folder: Path, *, without: tuple[str, ...] = ()) -> None:
        self.etc, self.var, self.state, self.runtime, self._bin = (folder / name for name in ("etc", "var", "state", "run", "bin"))
        for path in (self.etc, self.var, self.state, self.runtime, self._bin):
            path.mkdir()
        (self.state / "log").touch()
        (self.state / "zones").write_text("public home\n", encoding="utf-8")
        for name in _TOOLS:
            found = shutil.which(name, path="/usr/bin")
            if found and name not in without:
                (self._bin / name).symlink_to(Path("/host-bin") / Path(found).resolve().relative_to("/usr/bin"))
        for name, body in _STAND_INS.items():
            if name not in without:
                (self._bin / name).write_text(_RECORD + body, encoding="utf-8")
                (self._bin / name).chmod(0o755)

    def fail(self, *commands: str) -> None:
        """From now on these exact commands fail, and no other."""
        (self.state / "fail").write_text("".join(f"{command}\n" for command in commands), encoding="utf-8")

    def units(self, **states: str) -> None:
        """``headscale="enabled active"`` sets what the service manager answers."""
        for unit, words in states.items():
            for word in words.split():
                (self.state / f"{word}-{unit}").touch()

    def unit_states(self) -> set[str]:
        return {path.name for path in self.state.iterdir() if path.name.startswith(("enabled-", "active-"))}

    @property
    def commands(self) -> list[str]:
        return (self.state / "log").read_text(encoding="utf-8").splitlines()

    def files(self) -> dict[str, bytes]:
        """Every file under /etc with its content, to compare before and after."""
        return {str(path.relative_to(self.etc)): path.read_bytes() for path in sorted(self.etc.rglob("*")) if path.is_file()}

    def run(self, script: str, *argv: str, locale: str = "C.UTF-8", stdin: str = "") -> subprocess.CompletedProcess:
        system = [part for name in ("lib", "lib64", "share") if os.path.exists(f"/usr/{name}") for part in ("--ro-bind", f"/usr/{name}", f"/usr/{name}")]
        # fmt: off
        command = [
            "bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv", "--uid", "0", "--gid", "0",
            *system, "--ro-bind", "/usr/bin", "/host-bin", "--ro-bind", str(self._bin), "/usr/bin",
            "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--bind", str(self.etc), "/etc", "--bind", str(self.var), "/var", "--bind", str(self.state), "/state", "--bind", str(self.runtime), "/run",
            "--ro-bind", str(SCRIPTS / script), "/script", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LC_ALL", locale, "--setenv", "LANGUAGE", "C",
            "/usr/bin/bash", "/script", *argv,
        ]
        # fmt: on
        return subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=30, check=False)


def markers(result: subprocess.CompletedProcess) -> dict[str, str]:
    """The ``BRP_DATA`` lines, read as the application reads them."""
    from big_remote_play.utils.script_protocol import parse_script_line

    return {parsed[1]: parsed[2] for parsed in map(parse_script_line, result.stdout.splitlines()) if parsed[0] == "data"}

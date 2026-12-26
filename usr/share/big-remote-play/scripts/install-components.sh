#!/usr/bin/env bash
# Install the components Big Remote Play needs, with pacman, as root (pkexec).
# Used only where Pamac is not available; with Pamac the application asks
# Pamac directly and this helper does not run.
#
# Arguments: component ids (sunshine, moonlight, tailscale, zerotier,
# headscale_server, caddy, big_keyboard), or one
# id per stdin line. No package name comes from the caller: each id maps to a
# package below, resolved to the repository package that provides it
# (BigLinux ships Sunshine as sunshine-bin).
#
# Emits machine-readable markers (see script_protocol.py):
#   BRP_PHASE <fraction>          progress 0..1
#   BRP_DATA INSTALL_RESULT=ok    success sentinel
#   BRP_DATA SERVICE_FAILED=<units>  installed, but these services (separated by
#                                 commas) are not enabled and running; exit 5
# Other lines are human prose for the progress log.
set -u

export TEXTDOMAIN=big-remote-play
export TEXTDOMAINDIR="${TEXTDOMAINDIR:-/usr/share/locale}"
if [ -f /usr/bin/gettext.sh ]; then
	# shellcheck source=/dev/null
	. /usr/bin/gettext.sh
else
	gettext() { printf '%s' "$1"; }
fi

ids=("$@")
if [ "${#ids[@]}" -eq 0 ]; then
	while read -r line; do
		line="$(printf '%s' "$line" | tr -d '[:space:]')"
		[ -n "$line" ] && ids+=("$line")
	done
fi
if [ "${#ids[@]}" -eq 0 ]; then
	printf '%s\n' "$(gettext 'Nothing to install.')"
	exit 2
fi

packages=()
units=()
for component in "${ids[@]}"; do
	case "$component" in
	sunshine) packages+=("sunshine") ;;
	moonlight) packages+=("moonlight-qt") ;;
	tailscale | headscale)
		packages+=("tailscale")
		units+=("tailscaled")
		;;
	zerotier)
		packages+=("zerotier-one")
		units+=("zerotier-one")
		;;
	headscale_server) packages+=("headscale") ;;
	caddy) packages+=("caddy") ;;
	big_keyboard) packages+=("big-keyboard") ;;
	*)
		printf '%s: %s\n' "$(gettext 'Unknown component')" "$component"
		exit 2
		;;
	esac
done

if ! command -v pacman &>/dev/null; then
	printf '%s\n' "$(gettext 'The pacman package manager is not available on this system.')"
	exit 3
fi

# The repository package that provides each name, never an AUR build. A name
# no repository provides is reported, not handed to pacman to fail on.
resolved=()
for package in "${packages[@]}"; do
	provider="$(LC_ALL=C pacman -Sp --print-format '%n' "$package" 2>/dev/null | tail -n 1)"
	if [ -z "$provider" ]; then
		echo "BRP_DATA INSTALL_RESULT=unavailable"
		printf '%s: %s\n' "$(gettext 'Not in the repositories of this system')" "$package"
		exit 4
	fi
	resolved+=("$provider")
done

echo "BRP_PHASE 0.1"
printf '%s\n' "$(gettext 'Installing…')"
if ! pacman -S --needed --noconfirm "${resolved[@]}"; then
	printf '%s\n' "$(gettext 'The installation did not finish.')"
	exit 1
fi

echo "BRP_PHASE 0.8"
failed=""
for unit in "${units[@]}"; do
	systemctl enable --now "$unit" || failed="${failed:+$failed,}$unit"
done
if [ -n "$failed" ]; then
	printf '%s\n' "$(gettext 'Installed, but a background service did not start.')"
	echo "BRP_DATA SERVICE_FAILED=${failed}"
	exit 5
fi

echo "BRP_PHASE 1.0"
echo "BRP_DATA INSTALL_RESULT=ok"

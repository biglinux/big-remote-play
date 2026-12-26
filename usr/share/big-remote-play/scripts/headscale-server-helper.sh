#!/usr/bin/env bash
# Run a Headscale server on this computer behind Caddy (automatic HTTPS).
# Runs as root through pkexec (action br.com.biglinux.remoteplay.headscale-server).
#
# Commands (one per run, arguments validated here; nothing else is accepted):
#   configure HOST        point Headscale at https://HOST and serve it through Caddy
#   firewall              allow HTTP and HTTPS in firewalld or ufw, when one is active
#   create-user NAME      create the Headscale user NAME unless it exists
#   create-apikey         create an API key that expires in 90 days
#   register NAME CODE    approve the device waiting with CODE (hskey-authreq-…)
#                         for the user NAME, creating NAME first when missing
#   status                report the services and the configured address
#   unconfigure           undo "configure" and "firewall" (restores the saved
#                         configuration)
#   hosts-pin HOST        make HOST reach this computer directly (127.0.0.1 in
#                         /etc/hosts) when the router does not send this
#                         computer's own traffic back to it ("hairpin NAT")
#   hosts-unpin HOST      remove that line
#
# Safety:
#   * an existing Headscale configuration is changed only while it still has
#     the package's default address, or the address this helper wrote;
#   * an existing Caddy site file is replaced only when this helper wrote it;
#   * the original configuration is kept once as config.yaml.brp-backup;
#   * one run at a time changes the files, the services or the firewall;
#   * a "configure" that is refused or fails puts back everything it changed;
#   * Headscale keeps listening on 127.0.0.1 only; Caddy is the only listener
#     on the network (ports 80 and 443).
#
# Emits machine-readable markers (see script_protocol.py):
#   BRP_PHASE <fraction>     progress 0..1
#   BRP_DATA KEY=value       results; RESULT=ok on success
# The API key is printed once as BRP_DATA API_KEY=… for the calling program,
# which stores it in the keyring; it is never written to a file here.
# eval_gettext expands variables in deliberately single-quoted translation templates.
# shellcheck disable=SC2016
set -u
umask 077

export TEXTDOMAIN=big-remote-play
export TEXTDOMAINDIR="${TEXTDOMAINDIR:-/usr/share/locale}"
if [ -f /usr/bin/gettext.sh ]; then
	# shellcheck source=/dev/null
	. /usr/bin/gettext.sh
else
	gettext() { printf '%s' "$1"; }
	# The values are printed, never read again as a template.
	eval_gettext() {
		local rest="$1" name
		while [[ "$rest" =~ ^([^$]*)\$\{?([a-z_]+)\}?(.*)$ ]]; do
			name="${BASH_REMATCH[2]}"
			printf '%s%s' "${BASH_REMATCH[1]}" "${!name}"
			rest="${BASH_REMATCH[3]}"
		done
		printf '%s' "$rest"
	}
fi

# A link is followed, so that the file an administrator keeps elsewhere is the
# one that changes. New files are made in /etc/headscale, where only root writes.
CONFIG="$(readlink -f /etc/headscale/config.yaml)" || CONFIG=/etc/headscale/config.yaml
BACKUP=/etc/headscale/config.yaml.brp-backup
BEFORE_UNDO=/etc/headscale/config.yaml.brp-before-undo
SITE=/etc/caddy/conf.d/big-remote-play-headscale.caddy
MARKER="# Written by Big Remote Play"
DEFAULT_URL="http://127.0.0.1:8080"
BASE_DOMAIN="brp.internal"
# Loopback ports Headscale may use; the first free one is chosen (8080 is
# often taken by another web application or a container).
LISTEN_PORTS="8080 18080 18081 18082 18083 18084 18085 18086 18087 18088 18089"
METRICS_PORTS="9090 19090 19091 19092 19093 19094 19095"
GRPC_PORTS="50443 50444 50445 50446 50447 50448 50449"
# What unit_state gave for each service before the setup. No file: Caddy was
# enabled and active, Headscale was off. Released versions wrote empty files:
# Caddy was not enabled, Headscale was.
CADDY_MARK=/etc/headscale/.brp-enabled-caddy
HEADSCALE_KEEP=/etc/headscale/.brp-headscale-was-enabled
# One line for each firewall rule this helper added: "ufw PORT/tcp" or
# "firewalld ZONE permanent|running SERVICE".
FIREWALL_MARK=/etc/headscale/.brp-opened-firewall
CADDY_LOGS=/var/log/caddy
HOSTS=/etc/hosts
# Only root can create a file in /run.
LOCK=/run/big-remote-play-headscale.lock
HOSTS_MARK="# big-remote-play headscale"
LOCAL_PORT=""
LOCAL_LISTEN=""
# What roll_back needs to know about the "configure" in progress.
config_before=""
site_before=""
made_backup=""
made_caddy_mark=""
# Set when Caddy refused to reload: it still runs with its earlier settings.
kept_running=""
declare -A units_before=()

say() { printf '%s\n' "$1"; }
finish() {
	echo "BRP_DATA RESULT=$1"
	exit "${2:-0}"
}

# A second "configure" would keep the first one's half-made files as the settings
# to put back. Held until this script ends.
take_lock() {
	exec 9>>"$LOCK" || finish error 1
	flock -n 9 || finish in_progress 4
}

# Under a UTF-8 locale [a-z] and [0-9] also match accented letters and other digits.
matches() {
	local LC_ALL=C
	[[ "$1" =~ $2 ]]
}

valid_user() { matches "$1" '^[a-z0-9][a-z0-9._-]{0,62}$'; }

valid_domain() {
	[ "${#1}" -le 253 ] && matches "$1" '^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$'
}

valid_host() {
	local octet
	if matches "$1" '^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$'; then
		for octet in "${BASH_REMATCH[@]:1}"; do
			((10#$octet <= 255)) || return 1
		done
		return 0
	fi
	valid_domain "$1"
}

config_value() {
	# The value of a top-level key, without quotes.
	awk -v key="$1" '$1 == key":" { v = $2; gsub(/"|'\''/, "", v); print v; exit }' "$CONFIG"
}

require_programs() {
	if [ ! -x /usr/bin/headscale ] || [ ! -x /usr/bin/caddy ]; then
		say "$(gettext 'Headscale and Caddy must be installed first.')"
		finish not_installed 3
	fi
	if [ ! -f "$CONFIG" ]; then
		say "$(gettext 'The Headscale configuration file is missing.')"
		finish no_config 3
	fi
}

# PIDs listening on a TCP port (any address).
port_pids() {
	ss -ltnpH "( sport = :$1 )" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u
}

# Names of the programs listening on a TCP port, for the message.
port_names() {
	ss -ltnpH "( sport = :$1 )" 2>/dev/null | grep -o 'users:(("[^"]*"' | cut -d'"' -f2 | sort -u | paste -sd, -
}

# True when only the given systemd unit (or nothing) listens on the port.
port_free_for() {
	local port="$1" unit="$2" main pid pids
	[ -n "$(ss -ltnH "( sport = :$port )" 2>/dev/null)" ] || return 0
	pids="$(port_pids "$port")"
	# Something listens and its owner cannot be told: not free.
	[ -n "$pids" ] || return 1
	main="$(systemctl show -p MainPID --value "$unit" 2>/dev/null)"
	for pid in $pids; do
		[ "$pid" = "$main" ] && [ "$main" != 0 ] && continue
		# A child of the unit (Caddy may fork) counts as the unit.
		[ "$main" != 0 ] && [ "$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')" = "$main" ] && continue
		return 1
	done
	return 0
}

choose_port() {
	local port
	for port in $1; do
		if port_free_for "$port" headscale.service; then
			printf '%s' "$port"
			return 0
		fi
	done
	return 1
}

# The current loopback port of a listen key, when it is one of ours.
our_port() {
	local value="$1" list="$2" port
	port="${value##*:}"
	[ "${value%:*}" = "127.0.0.1" ] || return 1
	case " $list " in *" $port "*) printf '%s' "$port" ;; *) return 1 ;; esac
}

wait_health() {
	local _
	for _ in $(seq 1 30); do
		if curl -fsS --max-time 2 "http://127.0.0.1:${LOCAL_PORT}/health" >/dev/null 2>&1; then
			return 0
		fi
		sleep 1
	done
	return 1
}

# Turn a unit off; one that is already off, or not installed, is no failure.
turn_off() {
	systemctl disable --now "$1" >/dev/null 2>&1
	! systemctl is-active --quiet "$1" && ! systemctl is-enabled --quiet "$1" 2>/dev/null
}

# Put headscale or caddy back to the words unit_state gave for it.
restore_unit() {
	local unit="$1.service"
	# The service of a package removed since then has nothing to restore.
	if [ -n "$2" ] && [ "$(systemctl show -p LoadState --value "$unit" 2>/dev/null)" = not-found ]; then
		return 0
	fi
	case "$2" in
	*active*)
		if [ "$1" = headscale ]; then
			systemctl restart "$unit" || return 1
		elif [ -z "$kept_running" ]; then
			systemctl reload-or-restart "$unit" || return 1
		fi
		[[ "$2" == *enabled* ]] || systemctl disable "$unit"
		;;
	*enabled*) systemctl stop "$unit" ;;
	*) turn_off "$unit" ;;
	esac >/dev/null 2>&1
}

unit_state() {
	local words=""
	systemctl is-enabled --quiet "$1.service" 2>/dev/null && words="enabled "
	systemctl is-active --quiet "$1.service" && words+="active"
	printf '%s' "$words"
}

# Runs when "configure" ends before its success: refused, failed or interrupted.
# shellcheck disable=SC2329 # run by the EXIT trap
roll_back() {
	trap '' HUP INT TERM PIPE
	trap - EXIT
	local unit items left=()
	if [ -n "$site_before" ]; then
		mv -f "$site_before" "$SITE" || left+=("$site_before → $SITE")
	else
		rm -f "$SITE" || left+=("$SITE")
	fi
	if ! mv -f "$config_before" "$CONFIG"; then
		left+=("$config_before → $CONFIG")
	elif [ -n "$made_backup" ]; then
		rm -f "$BACKUP" "$HEADSCALE_KEEP" || left+=("$BACKUP")
	fi
	if [ -n "$made_caddy_mark" ]; then
		rm -f "$CADDY_MARK" || left+=("$CADDY_MARK")
	fi
	for unit in headscale caddy; do
		[ -n "${units_before[$unit]+recorded}" ] || continue
		restore_unit "$unit" "${units_before[$unit]}" || left+=("$unit.service")
	done
	if [ "${#left[@]}" = 0 ]; then
		say "$(gettext 'The previous settings are put back.')"
		return
	fi
	printf -v items '%s, ' "${left[@]}"
	echo "BRP_DATA NOT_RESTORED=${items%, }"
}

not_running() {
	# shellcheck disable=SC2034 # read by eval_gettext
	local program="${1^}"
	say "$(eval_gettext '${program} did not start.')"
	echo "BRP_DATA SERVICE=$1"
	finish not_running 1
}

# As the user of caddy.service: Caddy creates the log files a site names while
# it validates, and the service cannot open one that root created.
caddy_accepts_config() {
	# Give back the logs an earlier validation as root left behind. -execdir
	# and -h: the directory belongs to caddy, so nothing in it is followed.
	if [ -d "$CADDY_LOGS" ]; then
		find "$CADDY_LOGS" -type f -uid 0 -perm 0600 -execdir chown -h --from=root caddy:caddy {} +
	fi
	runuser -u caddy -- env HOME=/var/lib/caddy XDG_DATA_HOME=/var/lib \
		caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1
}

cmd_configure() {
	local host="$1" current listen base newbase="" tmp unit state
	valid_host "$host" || {
		say "$(gettext 'This server address is not valid.')"
		finish invalid 2
	}
	take_lock
	require_programs
	echo "BRP_PHASE 0.1"
	current="$(config_value server_url)"
	if [ "$current" != "$DEFAULT_URL" ] && [ "$current" != "https://${host}" ]; then
		say "$(eval_gettext 'Headscale on this computer is already set up for ${current}. Nothing was changed.')"
		echo "BRP_DATA CURRENT_URL=${current}"
		finish other_server 4
	fi
	listen="$(config_value listen_addr)"
	if ! our_port "$listen" "$LISTEN_PORTS" >/dev/null; then
		say "$(gettext 'Headscale on this computer uses a custom listen address. Nothing was changed.')"
		finish custom_listen 4
	fi
	if [ -e "$SITE" ] && ! grep -qF "$MARKER" "$SITE"; then
		say "$(gettext 'A Caddy site file with the same name already exists. Nothing was changed.')"
		finish caddy_conflict 4
	fi
	# HTTPS needs ports 80 and 443. Another web server or a container there
	# cannot share them with Caddy: refuse before changing anything.
	local busy="" names="" port
	for port in 80 443; do
		if ! port_free_for "$port" caddy.service; then
			busy="${busy:+$busy,}$port"
			names="${names:+$names,}$(port_names "$port")"
		fi
	done
	if [ -n "$busy" ]; then
		say "$(gettext 'Ports 80 and 443 are used by another program. Nothing was changed.')"
		echo "BRP_DATA BUSY_PORTS=${busy}"
		echo "BRP_DATA BUSY_BY=${names}"
		finish ports_busy 4
	fi
	local listen_port metrics_port grpc_port metrics grpc
	listen_port="$(choose_port "$LISTEN_PORTS")" || {
		say "$(gettext 'No free local port was found for Headscale. Nothing was changed.')"
		finish ports_busy 4
	}
	LOCAL_PORT="$listen_port"
	LOCAL_LISTEN="127.0.0.1:${LOCAL_PORT}"
	metrics="$(config_value metrics_listen_addr)"
	grpc="$(config_value grpc_listen_addr)"
	# The metrics and gRPC listeners move too, but only from their default
	# or a port this helper chose: a setting someone else made stays.
	metrics_port=""
	grpc_port=""
	if our_port "$metrics" "$METRICS_PORTS" >/dev/null; then
		metrics_port="$(choose_port "$METRICS_PORTS")" || metrics_port=""
	fi
	if our_port "$grpc" "$GRPC_PORTS" >/dev/null; then
		grpc_port="$(choose_port "$GRPC_PORTS")" || grpc_port=""
	fi

	say "$(gettext 'Configuring…')"
	trap 'rm -f "$config_before" "$site_before"; say "$(gettext "Nothing was changed.")"' EXIT
	config_before="$(mktemp /etc/headscale/.config-before.XXXXXX)" || finish error 1
	cp -p "$CONFIG" "$config_before" || finish error 1
	if [ -e "$SITE" ]; then
		# Outside conf.d: the Caddyfile may import everything in that folder.
		site_before="$(mktemp /etc/caddy/.brp-site-before.XXXXXX)" || finish error 1
		cp -p "$SITE" "$site_before" || finish error 1
	fi
	trap roll_back EXIT
	# The first setup keeps the original, and with it what Headscale was doing;
	# later the state before Big Remote Play is not known.
	if [ ! -e "$BACKUP" ]; then
		made_backup=1
		state="$(unit_state headscale)"
		if [ -n "$state" ]; then
			printf '%s\n' "$state" >"$HEADSCALE_KEEP" || finish error 1
		fi
		cp -p "$CONFIG" "$BACKUP" || finish error 1
	fi
	base="$(awk '$1 == "base_domain:" { v = $2; gsub(/"|'\''/, "", v); print v; exit }' "$CONFIG")"
	# The package's example.com is replaced only in the package's own settings.
	if [ "$current" = "$DEFAULT_URL" ] && [ "$base" = example.com ]; then
		newbase="$BASE_DOMAIN"
	# Headscale refuses a network name that the server's own address ends with.
	elif [ "$host" = "$base" ] || [[ "$host" == *."$base" ]]; then
		newbase="$BASE_DOMAIN"
		echo "BRP_DATA OLD_NETWORK_NAME=${base}"
		echo "BRP_DATA NETWORK_NAME=${newbase}"
	fi
	tmp="$(mktemp /etc/headscale/.config.XXXXXX)" || finish error 1
	awk -v url="https://${host}" -v newbase="$newbase" \
		-v listen="$LOCAL_LISTEN" -v metrics="${metrics_port:+127.0.0.1:$metrics_port}" -v grpc="${grpc_port:+127.0.0.1:$grpc_port}" '
		/^server_url:/ { print "server_url: " url; next }
		/^listen_addr:/ { print "listen_addr: " listen; next }
		/^metrics_listen_addr:/ && metrics != "" { print "metrics_listen_addr: " metrics; next }
		/^grpc_listen_addr:/ && grpc != "" { print "grpc_listen_addr: " grpc; next }
		/^[[:space:]]+base_domain:/ && newbase != "" {
			sub(/base_domain:.*/, "base_domain: " newbase); print; next
		}
		{ print }
	' "$CONFIG" >"$tmp" || {
		rm -f "$tmp"
		finish error 1
	}
	if ! { chmod --reference="$CONFIG" "$tmp" && chown --reference="$CONFIG" "$tmp" && mv -f "$tmp" "$CONFIG"; }; then
		rm -f "$tmp"
		finish error 1
	fi

	[ -d "${SITE%/*}" ] || mkdir -m 0755 "${SITE%/*}" || finish error 1
	tmp="$(mktemp /etc/caddy/.brp-site.XXXXXX)" || finish error 1
	if ! {
		printf '%s: Headscale behind HTTPS. Remove this file to undo.\n%s {\n\treverse_proxy %s\n}\n' "$MARKER" "$host" "$LOCAL_LISTEN" >"$tmp" &&
			chmod 0644 "$tmp" && mv -f "$tmp" "$SITE"
	}; then
		rm -f "$tmp"
		finish error 1
	fi
	if ! caddy_accepts_config; then
		say "$(gettext 'The HTTPS configuration was not accepted. Nothing was enabled.')"
		finish caddy_invalid 1
	fi

	echo "BRP_PHASE 0.5"
	say "$(gettext 'Starting…')"
	for unit in headscale caddy; do
		units_before[$unit]="$(unit_state "$unit")"
	done
	if [ "${units_before[caddy]}" != "enabled active" ] && [ ! -e "$CADDY_MARK" ]; then
		made_caddy_mark=1
		printf '%s\n' "${units_before[caddy]}" >"$CADDY_MARK" || finish error 1
	fi
	for unit in headscale caddy; do
		systemctl enable "$unit.service" >/dev/null 2>&1 || not_running "$unit"
	done
	systemctl restart headscale.service || not_running headscale
	if ! systemctl reload-or-restart caddy.service; then
		[[ "${units_before[caddy]}" == *active ]] && systemctl is-active --quiet caddy.service && kept_running=1
		not_running caddy
	fi
	echo "BRP_PHASE 0.7"
	say "$(gettext 'Checking…')"
	wait_health || not_running headscale
	trap - EXIT
	rm -f "$config_before" "$site_before"
	echo "BRP_DATA LISTEN=${LOCAL_LISTEN}"
	echo "BRP_PHASE 1.0"
	finish ok
}

# Remember a firewall rule before adding it, for "unconfigure".
remember_rule() {
	grep -qxF "$1" "$FIREWALL_MARK" 2>/dev/null || printf '%s\n' "$1" >>"$FIREWALL_MARK"
}

# The first rule of ufw for a TCP port from any address, without the leading "ufw".
ufw_rule() {
	local line
	while IFS= read -r line; do
		if matches "$line" "^ufw ((allow|deny|reject|limit)( log| log-all)? $1(/tcp)?( comment .*)?)\$"; then
			printf '%s' "${BASH_REMATCH[1]}"
			return
		fi
	done < <(ufw show added 2>/dev/null)
}

cmd_firewall() {
	local rule scope zone options port mine kept=""
	take_lock
	if systemctl is-active --quiet firewalld; then
		zone="$(firewall-cmd --get-default-zone)" || finish error 1
		for scope in permanent running; do
			options=(--quiet --zone="$zone")
			[ "$scope" = running ] || options+=(--permanent)
			for rule in http https; do
				firewall-cmd "${options[@]}" --query-service="$rule" && continue
				remember_rule "firewalld $zone $scope $rule" || finish error 1
				firewall-cmd "${options[@]}" --add-service="$rule" || finish error 1
			done
		done
		echo "BRP_DATA FIREWALL=firewalld"
		finish ok
	fi
	if command -v ufw >/dev/null 2>&1 && LC_ALL=C ufw status 2>/dev/null | grep -q '^Status: active'; then
		for port in 80 443; do
			mine="$(ufw_rule "$port")"
			case "$mine" in
			"")
				remember_rule "ufw $port/tcp" || finish error 1
				ufw allow "$port/tcp" >/dev/null || finish error 1
				;;
			allow*) ;;
			# "ufw allow" would replace what the person decided for this port.
			*) kept="${kept:+$kept, }$mine" ;;
			esac
		done
		echo "BRP_DATA FIREWALL=ufw"
		if [ -n "$kept" ]; then
			echo "BRP_DATA KEPT_RULES=${kept}"
			finish own_rule 4
		fi
		finish ok
	fi
	echo "BRP_DATA FIREWALL=none"
	finish ok
}

# Remove the firewall rules this helper added. A missing firewall has none.
close_firewall() {
	local tool where scope rule firewall remove zones failed=0
	[ -f "$FIREWALL_MARK" ] || return 0
	while read -r tool where scope rule; do
		case "$tool $scope" in
		"firewalld "*)
			command -v firewall-cmd >/dev/null 2>&1 || continue
			firewall=(firewall-cmd --permanent) remove=--remove-service
			if ! systemctl is-active --quiet firewalld; then
				# A stopped firewall has no running rules.
				[ "$scope" = permanent ] || continue
				firewall=(firewall-offline-cmd) remove=--remove-service-from-zone
			fi
			zones="$("${firewall[@]}" --get-zones)" || {
				failed=1
				continue
			}
			# The rules of a deleted zone went with it.
			[[ " $zones " == *" $where "* ]] || continue
			if [ "$scope" = running ]; then
				# What the permanent rules still allow is not ours to close.
				firewall-cmd --quiet --zone="$where" --permanent --query-service="$rule" && continue
				firewall=(firewall-cmd)
			fi
			"${firewall[@]}" --quiet --zone="$where" "$remove=$rule" || failed=1
			;;
		"ufw ")
			command -v ufw >/dev/null 2>&1 || continue
			ufw delete allow "$where" >/dev/null || failed=1
			;;
		esac
	done < <(sort "$FIREWALL_MARK") # the permanent rules of a zone come before its running ones
	[ "$failed" = 0 ] && rm -f "$FIREWALL_MARK"
}

cmd_create_user() {
	local name="$1" id
	valid_user "$name" || {
		say "$(gettext 'This name is not valid.')"
		finish invalid 2
	}
	command -v headscale >/dev/null 2>&1 || finish not_installed 3
	id="$(headscale users list -o json 2>/dev/null | jq -r --arg n "$name" '.[]? | select(.name == $n) | .id' | head -n 1)"
	if [ -z "$id" ]; then
		headscale users create "$name" >/dev/null 2>&1 || finish error 1
		id="$(headscale users list -o json 2>/dev/null | jq -r --arg n "$name" '.[]? | select(.name == $n) | .id' | head -n 1)"
	fi
	[ -n "$id" ] || finish error 1
	echo "BRP_DATA USER_ID=${id}"
	echo "BRP_DATA USER_NAME=${name}"
	finish ok
}

cmd_create_apikey() {
	local key
	command -v headscale >/dev/null 2>&1 || finish not_installed 3
	key="$(headscale apikeys create --expiration 90d 2>/dev/null | tail -n 1 | tr -d '[:space:]')"
	[ -n "$key" ] || finish error 1
	echo "BRP_DATA API_KEY=${key}"
	finish ok
}

cmd_register() {
	local name="$1" code="$2" id output node
	valid_user "$name" || {
		say "$(gettext 'This name is not valid.')"
		finish invalid 2
	}
	# The code a device shows: hskey-authreq-… (0.27+) or an older node key.
	matches "$code" '^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$' || {
		say "$(gettext 'This is not a code from the other device.')"
		finish invalid 2
	}
	command -v headscale >/dev/null 2>&1 || finish not_installed 3
	id="$(headscale users list -o json 2>/dev/null | jq -r --arg n "$name" '.[]? | select(.name == $n) | .id' | head -n 1)"
	if [ -z "$id" ]; then
		headscale users create "$name" >/dev/null 2>&1 || finish error 1
	fi
	if output="$(headscale auth register --auth-id="$code" --user="$name" -o json 2>&1)"; then
		:
	elif printf '%s' "$output" | grep -qi 'unknown command\|unknown flag'; then
		# Headscale before 0.29 registers with "nodes register --key".
		output="$(headscale nodes register --key="$code" --user="$name" -o json 2>&1)" || {
			printf '%s\n' "$output" | tail -n 3
			finish rejected 5
		}
	else
		printf '%s\n' "$output" | tail -n 3
		finish rejected 5
	fi
	node="$(printf '%s' "$output" | jq -r '(.given_name // .givenName // .name // "")' 2>/dev/null | head -n 1)"
	matches "$node" '^[A-Za-z0-9._-]{1,63}$' && echo "BRP_DATA NODE_NAME=${node}"
	echo "BRP_DATA USER_NAME=${name}"
	finish ok
}

cmd_status() {
	local value
	for unit in headscale caddy; do
		if systemctl is-active --quiet "$unit"; then value=active; else value=inactive; fi
		echo "BRP_DATA ${unit^^}=${value}"
	done
	[ -f "$CONFIG" ] && echo "BRP_DATA SERVER_URL=$(config_value server_url)"
	[ -f "$CONFIG" ] && echo "BRP_DATA LISTEN=$(config_value listen_addr)"
	[ -e "$SITE" ] && grep -qF "$MARKER" "$SITE" && echo "BRP_DATA OURS=yes"
	finish ok
}

# Rewrite /etc/hosts atomically with the awk program and options given,
# keeping its owner and mode. A symlinked /etc/hosts is written through to its
# target, never replaced by a file.
rewrite_hosts() {
	local tmp target
	target="$(readlink -f -- "$HOSTS")" || return 1
	tmp="$(mktemp "${target%/*}/.hosts.XXXXXX")" || return 1
	if awk "$@" "$target" >"$tmp" && chmod --reference="$target" "$tmp" && chown --reference="$target" "$tmp" && mv -f "$tmp" "$target"; then
		return 0
	fi
	rm -f "$tmp"
	return 1
}

cmd_hosts_pin() {
	local host="$1" line="127.0.0.1 $1 $HOSTS_MARK"
	valid_domain "$host" || {
		say "$(gettext 'This server address is not valid.')"
		finish invalid 2
	}
	take_lock
	if grep -qxF "$line" "$HOSTS"; then
		finish ok
	fi
	# A line someone else wrote for this name stays as it is.
	if awk -v h="$host" '!/^[[:space:]]*#/ { for (i = 2; i <= NF; i++) { if ($i ~ /^#/) break; if ($i == h) found = 1 } } END { exit !found }' "$HOSTS"; then
		say "$(gettext 'This name is already set in /etc/hosts. Nothing was changed.')"
		finish hosts_conflict 4
	fi
	rewrite_hosts -v line="$line" '{ print } END { print line }' || finish error 1
	finish ok
}

cmd_hosts_unpin() {
	local line="127.0.0.1 $1 $HOSTS_MARK"
	valid_domain "$1" || finish invalid 2
	take_lock
	grep -qxF "$line" "$HOSTS" || finish ok
	rewrite_hosts -v line="$line" '$0 != line' || finish error 1
	finish ok
}

cmd_unconfigure() {
	local tmp ours="" failed="" state=""
	take_lock
	# Only what this helper set up is undone.
	if [ -e "$SITE" ] && grep -qF "$MARKER" "$SITE"; then
		ours=1
	elif [ ! -f "$BACKUP" ]; then
		finish nothing
	fi
	if [ -f "$BACKUP" ] && [ "$(<"$BACKUP")" != "$([ -f "$CONFIG" ] && cat "$CONFIG")" ]; then
		# Changes made after setup are kept beside it, then the original goes back.
		if [ -f "$CONFIG" ] && ! cp -p --backup=numbered "$CONFIG" "$BEFORE_UNDO"; then
			finish error 1
		fi
		tmp="$(mktemp /etc/headscale/.config.XXXXXX)" || finish error 1
		if ! { cp -p "$BACKUP" "$tmp" && mv -f "$tmp" "$CONFIG"; }; then
			rm -f "$tmp"
			finish error 1
		fi
	fi
	if [ -n "$ours" ]; then
		rm -f "$SITE" || failed=1
	fi
	if [ -e "$HEADSCALE_KEEP" ]; then
		state="$(<"$HEADSCALE_KEEP")"
		state="${state:-enabled active}"
	fi
	restore_unit headscale "$state" || failed=1
	if [ -f "$CADDY_MARK" ]; then
		restore_unit caddy "$(<"$CADDY_MARK")" || failed=1
	elif systemctl is-active --quiet caddy.service; then
		restore_unit caddy "enabled active" || failed=1
	fi
	close_firewall || failed=1
	# The backup and the marks stay until all of it is undone: the next run
	# then finishes what this one could not.
	[ -z "$failed" ] || finish error 1
	rm -f "$BACKUP" "$HEADSCALE_KEEP" "$CADDY_MARK" || finish error 1
	finish ok
}

command="${1:-}"
case "$command" in
configure) [ $# -eq 2 ] || finish invalid 2; cmd_configure "$2" ;;
firewall) [ $# -eq 1 ] || finish invalid 2; cmd_firewall ;;
create-user) [ $# -eq 2 ] || finish invalid 2; cmd_create_user "$2" ;;
create-apikey) [ $# -eq 1 ] || finish invalid 2; cmd_create_apikey ;;
register) [ $# -eq 3 ] || finish invalid 2; cmd_register "$2" "$3" ;;
status) [ $# -eq 1 ] || finish invalid 2; cmd_status ;;
unconfigure) [ $# -eq 1 ] || finish invalid 2; cmd_unconfigure ;;
hosts-pin) [ $# -eq 2 ] || finish invalid 2; cmd_hosts_pin "$2" ;;
hosts-unpin) [ $# -eq 2 ] || finish invalid 2; cmd_hosts_unpin "$2" ;;
*) finish invalid 2 ;;
esac

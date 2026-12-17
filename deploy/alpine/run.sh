#!/bin/sh
# What the OpenRC service runs (as user cartridge). Loads /etc/conf.d/cartridge, exporting every
# variable it sets, then replaces itself with the server so supervise-daemon watches the server
# process itself. This is the one place settings are loaded; the init script does not export them.
# With arguments it runs that subcommand instead, with the same settings, so `check` and `sync`
# see what the service sees:
#   su -s /bin/sh cartridge -c /opt/cartridge/current/run.sh          # serve, in the foreground
#   su -s /bin/sh cartridge -c '/opt/cartridge/current/run.sh check'
# (/opt/cartridge/run.sh after a plain install.sh, without ha-deploy.)
set -eu
CONF="${CARTRIDGE_CONF:-/etc/conf.d/cartridge}"
if [ -r "$CONF" ]; then
	set -a # export every variable the file sets
	# shellcheck disable=SC1090
	. "$CONF"
	set +a
elif [ -e "$CONF" ]; then
	echo "cartridge: $CONF exists but isn't readable by $(id -un); its settings were NOT loaded (expected root:cartridge 0640)" >&2
fi
# The venv beside this script: /opt/cartridge/venv after install.sh, or the release's own under
# ha-deploy's release mode, where this is /opt/cartridge/current/run.sh, a link into
# /opt/cartridge/releases/<sha> (hence readlink: the server keeps running, and reporting, the release
# it started from even after `current` moves on). `python -m cartridge`, not the venv's `cartridge`
# script: that script names the interpreter by the path the venv was built at, and a release is
# built in one place and run from another.
here=$(dirname "$(readlink -f "$0")")
PYTHON="$here/venv/bin/python"
if [ "$#" -gt 0 ]; then
	exec "$PYTHON" -m cartridge "$@"
fi
exec "$PYTHON" -m cartridge serve

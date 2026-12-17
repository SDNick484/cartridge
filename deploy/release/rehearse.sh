#!/bin/sh
# CI: rehearse ha-deploy's release mode against this repo, with the real deployer, in a
# throwaway Alpine container of the deploy host's release.
#
#   docker run --rm -v "$PWD":/src:ro alpine:3.24 sh /src/deploy/release/rehearse.sh
#
# It installs ha-deploy (pinned below), installs Cartridge the plain way (install.sh) with a marker
# in its settings (/etc/conf.d/cartridge), in its devices (/etc/cartridge/devices.yaml), and in its
# data (/var/lib/cartridge), and then:
#   1. adopts it into release mode at the commit under test (A): `ha-deploy manifest-check` passes,
#      the build runs unprivileged, the service restarts from /opt/cartridge/current, /healthz
#      reports A, and all three markers survive
#   2. deploys a second commit (B) and sees /healthz report B, and the server running B
#   3. deploys a commit that cannot start (C) and sees the deployer put B back by itself
#   4. removes what install.sh left behind and checks that run.sh (`check` through it) and the
#      service still work
# Prints "ALL OK" last. It tests the commit that is checked out (HEAD), not uncommitted changes.
# What it cannot show: OpenRC as PID 1, the real network, real MiSTers, and the real settings.
#
# The config it runs with is what install.sh ships, unchanged apart from the markers:
# conf.d.example (LAN app on 0.0.0.0:8770, remote app off) and devices.yaml.example (two MiSTers at
# documentation addresses, 192.0.2.10 and .11, where nothing answers). Cartridge serves with its
# devices offline and reconnects with backoff; /healthz depends only on the database, so it is 200
# throughout. That is all a deploy needs to show: the server runs from the new release's
# interpreter and reports its commit. Simulated devices (the `alpine` smoke test's) would need a
# second process that outlives every restart and rollback here, for nothing a deploy checks.
set -eu

# The ha-deploy commit this was written against (docs/contract.md, schema 1). Bump it with the contract.
HA_DEPLOY_REPO=https://github.com/SDNick484/ha-deploy
HA_DEPLOY_SHA=6506e141c1c964bdfbd9c1c831830609f5f2e29e

ID=cartridge
SERVICE=cartridge
SVC_USER=cartridge
PKG=cartridge
DEST=/opt/cartridge
CONF=/etc/conf.d/cartridge
DEVICES=/etc/cartridge/devices.yaml
DATA=/var/lib/cartridge
LOG=/var/log/cartridge/cartridge.log
HEALTH=http://127.0.0.1:8770/healthz
CHECKOUT=/srv/apps/cartridge
ORIGIN=/srv/origin/cartridge.git
WORK=/srv/origin/work
STATE=/var/lib/ha-deploy-status/$ID.json

step() { printf '\n==== %s\n' "$*"; }
dump() {
	for f in $(ls -t /var/log/ha-deploy/$ID/*.log 2>/dev/null | head -n 2); do
		printf '\n---- %s\n' "$f"; tail -n 60 "$f"
	done
	[ -f $LOG ] && { printf '\n---- service log\n'; tail -n 30 $LOG; }
	[ -f "$STATE" ] && { printf '\n---- %s\n' "$STATE"; cat "$STATE"; }
	return 0
}
fail() {
	printf '\nFAIL: %s\n' "$*" >&2
	echo "::error title=Release rehearsal failed::$*"
	dump
	exit 1
}
ok() { printf 'ok: %s\n' "$*"; }
as_deploy() { su -s /bin/sh deploy -c "cd / && $*"; }
git_deploy() { as_deploy "git -c user.name=Rehearsal -c user.email=rehearsal@example.com $*"; }
as_service() { su -s /bin/sh $SVC_USER -c "$*"; }
health_commit() {
	curl -s -m 5 "$HEALTH" 2>/dev/null |
		python3 -c 'import json, sys; print(json.load(sys.stdin).get("commit", ""))' 2>/dev/null || true
}
wait_commit() {
	for _ in $(seq 150); do [ "$(health_commit)" = "$1" ] && return 0; sleep 0.2; done
	return 1
}
state() { python3 -c 'import json, sys; print(eval(sys.argv[2], {"s": json.load(open(sys.argv[1]))}))' "$STATE" "$1"; }
# The interpreter the running server was started with (its argv[0]), from /proc: busybox ps cuts
# long command lines short.
server_exe() {
	for d in /proc/[0-9]*; do
		if tr '\0' ' ' <"$d/cmdline" 2>/dev/null | grep -q -- "-m $PKG serve "; then
			tr '\0' '\n' <"$d/cmdline" | sed -n 1p
			return 0
		fi
	done
	return 0
}
# The server is running from the code under $1 (a directory prefix such as $DEST/venv or
# $DEST/releases/<sha>/venv).
runs_from() {
	case $(server_exe) in $1/*) ;; *) fail "the server runs '$(server_exe)', expected $1" ;; esac
}
markers_intact() {
	grep -q '^# rehearsal marker$' $CONF || fail "$1 lost the marker in $CONF"
	grep -q '^# rehearsal marker$' $DEVICES || fail "$1 lost the marker in $DEVICES"
	[ "$(cat $DATA/marker)" = marker ] || fail "$1 lost the marker in $DATA"
	[ -s $DATA/cartridge.db ] || fail "$1 lost the database in $DATA"
}

step "What the host already has: OpenRC, git, curl"
apk add --no-cache openrc git curl python3 >/dev/null
# OpenRC in a container: it needs to believe it has booted, and that the network (which the
# service `need`s) is provided by the host
printf 'rc_sys="docker"\nrc_provide="loopback net"\n' >>/etc/rc.conf
mkdir -p /run/openrc /etc/logrotate.d && touch /run/openrc/softlevel

step "ha-deploy at ${HA_DEPLOY_SHA%"${HA_DEPLOY_SHA#???????}"}"
git clone -q "$HA_DEPLOY_REPO" /tmp/ha-deploy
git -C /tmp/ha-deploy -c advice.detachedHead=false checkout -q "$HA_DEPLOY_SHA"
sh /tmp/ha-deploy/install.sh >/tmp/ha-deploy-install.log 2>&1 || { cat /tmp/ha-deploy-install.log; fail "ha-deploy's install.sh failed"; }

step "The repo: A is the commit under test, B is a good change, C cannot start"
A=$(git -c safe.directory=/src -C /src rev-parse HEAD)
install -d -o deploy -g deploy /srv/origin /srv/apps
git -c safe.directory='*' clone -q --bare file:///src "$ORIGIN"
chown -R deploy:deploy "$ORIGIN"
git_deploy "clone -q $ORIGIN $WORK"
git_deploy "-C $WORK checkout -q -B main $A"
as_deploy "echo '# rehearsal: release B' >>$WORK/src/$PKG/__init__.py"
git_deploy "-C $WORK commit -q -am B"
B=$(as_deploy "git -C $WORK rev-parse HEAD")
as_deploy "echo 'raise SystemExit(\"rehearsal: release C cannot start\")' >$WORK/src/$PKG/__main__.py"
git_deploy "-C $WORK commit -q -am C"
C=$(as_deploy "git -C $WORK rev-parse HEAD")
git_deploy "-C $WORK push -q -f $ORIGIN $A:refs/heads/main"
git_deploy "clone -q -b main $ORIGIN $CHECKOUT"
echo "A=$A B=$B C=$C"

step "0. the plain install (install.sh), running, with a marker in the settings, the devices, and the data"
cp -R /src /tmp/app # pip builds beside the sources, and /src is read-only
sh /tmp/app/deploy/alpine/install.sh /tmp/app >/dev/null
[ "$(sed -n 1p $DEST/COMMIT)" = "$A" ] || fail "install.sh did not stamp A in $DEST/COMMIT"
echo '# rehearsal marker' >>$CONF
echo '# rehearsal marker' >>$DEVICES
as_service "echo marker >$DATA/marker"
start=$(date +%s)
rc-service $SERVICE start >/dev/null
wait_commit "$A" || fail "the plain install does not report A on $HEALTH"
echo "cold start to /healthz: $(($(date +%s) - start)) s"
runs_from "$DEST/venv"
ok "install.sh's service is running from $DEST/venv and reports A"

step "1. adopt at A, over the running plain install"
cat >/etc/ha-deploy/projects.conf <<REG
$ID name="Cartridge" mode=release repo=SDNick484/cartridge src=$CHECKOUT dest=$DEST service=$SERVICE user=$SVC_USER health=$HEALTH data=$DATA checks="release,alpine"
REG
/opt/ha-deploy/bin/ha-deploy-root sync-doas
as_deploy "ha-deploy manifest-check $CHECKOUT/deploy/app.toml" || fail "deploy/app.toml is not a valid manifest"
as_deploy "ha-deploy manifest-check $CHECKOUT/deploy/app.toml --project $ID" || fail "deploy/app.toml is outside the registry pins"
as_deploy "ha-deploy adopt $ID --sha $A" || fail "adopt failed"
wait_commit "$A" || fail "health reports '$(health_commit)' after adopt, expected A"
[ "$(readlink -f $DEST/current)" = "$DEST/releases/$A" ] || fail "current points at $(readlink -f $DEST/current)"
runs_from "$DEST/releases/$A/venv"
[ "$(state 's["result"]')" = adopted ] || fail "state file result is $(state 's["result"]')"
markers_intact adopt
[ "$(sed -n 1p $DEST/current/COMMIT)" = "$A" ] || fail "COMMIT in the release is not A"
ok "adopted: the server runs releases/A, health reports A, and all three markers survive"

step "2. deploy B"
git_deploy "-C $WORK push -q $ORIGIN $B:refs/heads/main"
as_deploy "ha-deploy run $ID deploy" >/dev/null || fail "deploy of B failed"
wait_commit "$B" || fail "health reports '$(health_commit)', expected B"
runs_from "$DEST/releases/$B/venv"
[ "$(state '(s["result"], s["running"], s["previous"])')" = "('deployed', '$B', '$A')" ] || fail "state file after B: $(state 's')"
loose=$(find $DEST/releases $DEST/current ! -type l \( ! -user root -o -perm -0020 -o -perm -0002 \) | head -n 5)
[ -z "$loose" ] || fail "not root-owned, or writable by others, in a release: $loose"
markers_intact "the deploy of B"
ok "deployed B: health reports B, and the server runs releases/B"

step "3. deploy C, which cannot start: the deployer must put B back"
git_deploy "-C $WORK push -q $ORIGIN $C:refs/heads/main"
if as_deploy "ha-deploy run $ID deploy" >/dev/null; then fail "deploy of C reported success"; fi
wait_commit "$B" || fail "health reports '$(health_commit)' after the rollback, expected B"
runs_from "$DEST/releases/$B/venv"
[ "$(state 's["result"]')" = rolled_back ] || fail "state file result is $(state 's["result"]')"
[ "$(state '"'"$C"'" in s["bad"]')" = True ] || fail "C is not on the state file's bad list"
markers_intact "the rollback"
ok "C was rolled back: health reports B, the server runs releases/B, C is marked bad, and all three markers survive"

step "4. without what install.sh left in $DEST: run.sh check and a restart"
rm -rf $DEST/venv $DEST/run.sh $DEST/COMMIT
# check exits 1 here (the example MiSTers never answer), but it must load the settings and devices
# through the release's run.sh and reach the database
out=$(as_service "$DEST/current/run.sh check" 2>&1) || true
printf '%s\n' "$out"
printf '%s\n' "$out" | grep -q '^family-room: ' || fail "run.sh check did not read $DEVICES"
printf '%s\n' "$out" | grep -q '^database: ok$' || fail "run.sh check did not reach the database"
rc-service $SERVICE restart >/dev/null
wait_commit "$B" || fail "after a restart health reports '$(health_commit)', expected B"
runs_from "$DEST/releases/$B/venv"
ok "run.sh and the service need only $DEST/current"

rc-service $SERVICE stop >/dev/null
printf '\nALL OK\n'

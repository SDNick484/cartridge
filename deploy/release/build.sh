#!/bin/sh
# Build one release for ha-deploy's release mode (deploy/app.toml names this as `build`).
#
# ha-deploy runs it as the unprivileged deploy-build user, in a read-only export of the commit (no
# .git), with only PATH, HOME, HADEPLOY_OUT, and HADEPLOY_SHA set. Everything Cartridge needs to run
# goes into $HADEPLOY_OUT, which ha-deploy then installs as /opt/cartridge/releases/<sha> and stamps
# with COMMIT (what the LAN app's /healthz reports). The output is the venv and run.sh, nothing else:
# no COMMIT or .ha-deploy (ha-deploy writes those), and no link that leaves the tree.
#
# The release has to work from a different path than it was built in:
#   - `venv --copies`: a default venv links bin/python3 to /usr/bin/python3, a link that leaves
#     the tree, which ha-deploy refuses.
#   - run.sh starts the server with `python -m cartridge`, never through venv/bin/cartridge: that
#     script's first line is the interpreter's build-time path.
# It starts nothing, so nothing outlives it.
set -eu
: "${HADEPLOY_OUT:?run by ha-deploy, or set HADEPLOY_OUT to an empty directory}"

# setuptools writes build/ and *.egg-info beside the sources, and the export is read-only: build
# from a copy.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp -R . "$work/src"

python3 -m venv --copies "$HADEPLOY_OUT/venv"
"$HADEPLOY_OUT/venv/bin/python" -m pip install --quiet --disable-pip-version-check --no-cache-dir "$work/src"
install -m 0755 deploy/alpine/run.sh "$HADEPLOY_OUT/run.sh"

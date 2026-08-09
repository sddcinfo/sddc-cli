#!/bin/bash
# First-boot bootstrap: build the sddc-cli venv offline from the provisioning
# server's wheelhouse. No host/target python-version equality required - we
# build against the target's OWN python; the wheelhouse was built natively for
# that version during `sddc gb10 serve up`.
#
# Written to /usr/local/sbin by the OEM seed's write_files and run from its
# runcmd on first boot (the OEM-seed path, not subiquity late-commands).
set -euo pipefail

# Retry a network-touching command across transient drops on a flaky uplink, and
# a resumable download helper (dl <url> <out>). Used for every fetch below.
retry() { n=0; until "$@"; do n=$((n+1)); [ "$n" -ge 5 ] && return 1; echo "retry $n: $*" >&2; sleep $((n*3)); done; }
dl() { retry curl -fSL -C - --retry 3 --retry-all-errors --connect-timeout 30 -o "$2" "$1"; }

# Provisioning server is resolved dynamically - never baked. Order: explicit env
# override → the address persisted at install by oem-iso-cfg.sh (parsed from the
# boot cmdline's url=) → the boot cmdline itself as a last resort.
SERVER="${SDDC_PROVISIONING_SERVER:-}"
if [ -z "$SERVER" ] && [ -r /etc/sddc-provisioning-server ]; then
    SERVER="$(cat /etc/sddc-provisioning-server)"
fi
if [ -z "$SERVER" ]; then
    _host=$(sed -n 's#.*url=http://\([^/ ]*\).*#\1#p' /proc/cmdline | head -1)
    [ -n "$_host" ] && SERVER="http://$_host"
fi
if [ -z "$SERVER" ]; then
    echo "ERROR: provisioning server unknown (not in env, /etc/sddc-provisioning-server, or url= on cmdline)" >&2
    exit 65
fi

# 1. Read target_python + bundle dir from the centralized manifest (the single
# source of truth). awk avoids needing python-yaml before any venv.
MANIFEST=$(retry curl -fsSL "$SERVER/manifest.yaml")
TARGET_PY=$(printf '%s\n' "$MANIFEST" | awk '/^target_python:/ {gsub(/["'\'']/, "", $2); print $2}')
SDDC_BUNDLE_DIR=$(printf '%s\n' "$MANIFEST" | awk '/^  dir:/ {gsub(/["'\'']/, "", $2); print $2; exit}')
SDDC_BUNDLE_DIR="${SDDC_BUNDLE_DIR:-repos/sddc-cli-bundle}"
if [ -z "$TARGET_PY" ]; then
    echo "ERROR: manifest.yaml missing target_python field - staging incomplete" >&2
    exit 65
fi

# Read a field from the manifest's `mise:` block (the staged prepared-runtime
# contract written by `sddc gb10 serve`'s _stage_mise_python).
mise_get() {
    printf '%s\n' "$MANIFEST" | awk -v k="$1:" '
        /^mise:/ {inb=1; next}
        /^[^ ]/  {inb=0}
        inb && $1==k {gsub(/["'\'']/, "", $2); print $2; exit}'
}
MISE_TAR=$(mise_get tar)
MISE_INTERP=$(mise_get interpreter)
MISE_INSTALL_PATH=$(mise_get install_path)

# 1b. Preconditions (P1.4): the wheelhouse provides neither the python
# interpreter nor git. DGX OS 7 ships git (verified 2026-05-28) + python3.12,
# but the sddc stack standardizes on python ${TARGET_PY}. git is required
# later by `sddc gb10 onboard` (clones repo bundles); fail loud now if absent.
if ! command -v git >/dev/null 2>&1; then
    echo "ERROR: git not found - required to clone repo bundles during onboard." >&2
    echo "       (DGX OS 7 ships git; install it if this is a different base.)" >&2
    exit 65
fi

PYBIN=$(command -v "python${TARGET_PY}" || true)
if [ -z "$PYBIN" ] && [ -n "$MISE_INTERP" ] && [ -x "$MISE_INTERP" ]; then
    PYBIN="$MISE_INTERP"
fi
if [ -z "$PYBIN" ]; then
    # DGX OS ships the Ubuntu system python (3.12); the sddc stack is
    # standardized on python ${TARGET_PY}. Consume the STAGED prepared runtime
    # (a relocatable python tree tarred by `sddc gb10 serve`), never `mise
    # install` - that hits GitHub and breaks on a flaky / air-gapped uplink.
    if [ -z "$MISE_TAR" ] || [ -z "$MISE_INSTALL_PATH" ] || [ -z "$MISE_INTERP" ]; then
        echo "ERROR: python${TARGET_PY} absent and manifest has no staged mise runtime" >&2
        echo "       (re-run 'sddc gb10 serve' so the prepared python is staged)" >&2
        exit 65
    fi
    echo "Fetching prepared python from $SERVER/mise/$MISE_TAR ..."
    dl "$SERVER/mise/$MISE_TAR" "/tmp/$MISE_TAR" || { echo "ERROR: staged python fetch failed" >&2; exit 65; }
    if EXP=$(retry curl -fsSL "$SERVER/mise/$MISE_TAR.sha256" 2>/dev/null); then
        echo "${EXP%% *}  /tmp/$MISE_TAR" | sha256sum -c - \
            || { echo "ERROR: staged python sha256 mismatch" >&2; exit 65; }
    fi
    parent=$(dirname "$MISE_INSTALL_PATH")
    mkdir -p "$parent"
    tar -C "$parent" -xf "/tmp/$MISE_TAR"
    rm -f "/tmp/$MISE_TAR"
    PYBIN="$MISE_INTERP"
fi
if [ -z "$PYBIN" ] || [ ! -x "$PYBIN" ]; then
    echo "ERROR: could not provision python${TARGET_PY} from the staged runtime" >&2
    exit 65
fi
echo "Using $($PYBIN -V) at $PYBIN (target_python=$TARGET_PY from manifest)"

# 2. Fetch the wheelhouse (path from manifest, not hardcoded).
mkdir -p /opt/sddc-cli /var/cache/sddc-cli-wheels
WHEELHOUSE_URL="$SERVER/${SDDC_BUNDLE_DIR}/wheels"
for whl in $(retry curl -s "$WHEELHOUSE_URL/" | grep -oE 'href="[^"]+\.whl"' | cut -d'"' -f2); do
    dl "$WHEELHOUSE_URL/$whl" "/var/cache/sddc-cli-wheels/$whl"
done

# 3. Build the venv against THIS machine's python - shebangs/pyvenv.cfg are
# correct by construction, no relocation needed.
"$PYBIN" -m venv /opt/sddc-cli/.venv
/opt/sddc-cli/.venv/bin/pip install --upgrade --no-index --find-links=/var/cache/sddc-cli-wheels pip
/opt/sddc-cli/.venv/bin/pip install --no-index --find-links=/var/cache/sddc-cli-wheels sddc-cli

# 4. Wire the entrypoint.
ln -sf /opt/sddc-cli/.venv/bin/sddc /usr/local/bin/sddc

# 5. Smoke test - sddc MUST be runnable before sddc-onboard.service fires.
/usr/local/bin/sddc --version
echo "sddc-cli bootstrap complete."

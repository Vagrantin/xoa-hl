#!/bin/bash
# Install the optional Laya runtime for the XOA-HL assistant.
# Hash-locked venv, pinned checkpoint verified by sha256, loopback service key.
# Run by an administrator; downloads from PyPI, download.pytorch.org and Hugging Face.
set -euo pipefail

SHARE=/usr/share/xoa-hl/laya
VENV=/opt/xoa-hl-laya/venv
STATE=/var/lib/xoa-hl-laya
ENVF=/etc/xoa-hl/laya.env
REPO=convaiinnovations/laya
REVISION=55cf4c4ebb4ebe31b2550e8bdf3bd21b99753851
PYTHON=${PYTHON:-/usr/bin/python3.12}

[ "$(id -u)" -eq 0 ] || { echo "Run as root." >&2; exit 1; }
[ -x "$PYTHON" ] || { echo "Python 3.12 is required: dnf install python3.12" >&2; exit 1; }

# Laya needs about 1.2 GB next to xo-server; a 3 GiB guest reports about 2.64 GiB MemTotal.
mem_kib=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
if [ "$mem_kib" -lt 2600000 ] && [ "${XOA_HL_LAYA_ALLOW_LOW_MEMORY:-}" != 1 ]; then
    echo "The assistant needs an appliance with 3 GiB of memory (found $((mem_kib / 1024)) MiB)." >&2
    echo "Give the VM 3 GiB, or set XOA_HL_LAYA_ALLOW_LOW_MEMORY=1 to install anyway." >&2
    exit 1
fi

id xoa-hl-laya >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --shell /sbin/nologin xoa-hl-laya
install -d -o xoa-hl-laya -g xoa-hl-laya -m 0750 "$STATE" "$STATE/hf"

# Rebuild the venv only when the lock changes; the marker is written last.
lock_sha=$(sha256sum "$SHARE/requirements.lock" | cut -d' ' -f1)
if [ "$(cat "$VENV/.lock.sha256" 2>/dev/null)" = "$lock_sha" ]; then
    echo "Laya venv matches the lock."
else
    echo "Building the Laya venv from the lock (about 1 GB)..."
    rm -rf "$VENV"
    install -d -m 0755 "$(dirname "$VENV")"
    "$PYTHON" -m venv "$VENV"
    "$VENV/bin/pip" install --quiet --no-input --disable-pip-version-check --no-cache-dir \
        --require-hashes --only-binary :all: --no-deps -r "$SHARE/requirements.lock"
    echo "$lock_sha" > "$VENV/.lock.sha256"
fi

# Fetch exactly the files checkpoint.sha256 lists, at the pinned revision, then verify them.
echo "Fetching $REPO@$REVISION (multilingual checkpoint, about 650 MB)..."
# Checkpoint file names hold no spaces or glob characters; plain word splitting keeps sh -n happy.
files=$(awk '{print $2}' "$SHARE/checkpoint.sha256")
snapshot=$(runuser -u xoa-hl-laya -- env HF_HOME="$STATE/hf" HF_HUB_DISABLE_TELEMETRY=1 \
    "$VENV/bin/python" -I -c '
import sys
from huggingface_hub import snapshot_download
print(snapshot_download(sys.argv[1], revision=sys.argv[2], allow_patterns=sys.argv[3:]))
' "$REPO" "$REVISION" $files | tail -n1)
[ "$(basename "$snapshot")" = "$REVISION" ] || { echo "Snapshot is not at $REVISION." >&2; exit 1; }
(cd "$snapshot" && sha256sum --quiet -c "$SHARE/checkpoint.sha256") || { echo "Checkpoint digest mismatch." >&2; exit 1; }

# Service environment: a random key, and the digests laya-serve checks before loading weights.
key=$(sed -n 's/^LAYA_API_KEY=//p' "$ENVF" 2>/dev/null || true)
[ -n "$key" ] || key=$(head -c 32 /dev/urandom | base64 | tr -d '\n=+/')
digests=$("$VENV/bin/python" -I -c '
import json, sys
pins = {}
for line in open(sys.argv[1]):
    digest, path = line.split()
    folder, _, rest = path.partition("/")
    pins.setdefault(folder, {})[rest] = digest
print(json.dumps(pins, separators=(",", ":")))
' "$SHARE/checkpoint.sha256")
umask 027
cat > "$ENVF.new" << EOF
LAYA_API_KEY=$key
LAYA_SHA256_DIGESTS=$digests
EOF
chown root:xoa-hl-laya "$ENVF.new"
chmod 0640 "$ENVF.new"
mv "$ENVF.new" "$ENVF"

# The package ships no active unit; opting in here is what installs it.
install -m 0644 "$SHARE/xoa-hl-laya.service" /etc/systemd/system/xoa-hl-laya.service
systemctl daemon-reload

echo "Laya is installed. Start it with: systemctl enable --now xoa-hl-laya"

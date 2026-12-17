#!/bin/bash
# Install the optional small language model for the XOA-HL assistant.
# Downloads one pinned GGUF file from Hugging Face, checks its sha256, writes a loopback key and the unit.
set -euo pipefail

SHARE=/usr/share/xoa-hl/slm
STATE=/var/lib/xoa-hl-slm
ENVF=/etc/xoa-hl/slm.env
CONFIG=/etc/xoa-hl/assistant.json

[ "$(id -u)" -eq 0 ] || { echo "Run as root." >&2; exit 1; }
field() { python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$SHARE/model.json" "$1"; }
name=$(field name); repo=$(field repository); rev=$(field revision); file=$(field file); sum=$(field sha256)

# Laya, the SLM and xo-server together need a 4 GiB appliance; it reports about 3.6 GiB MemTotal.
mem_kib=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
if [ "$mem_kib" -lt 3500000 ] && [ "${XOA_HL_SLM_ALLOW_LOW_MEMORY:-}" != 1 ]; then
    echo "The language model needs an appliance with 4 GiB of memory (found $((mem_kib / 1024)) MiB)." >&2
    echo "Give the VM 4 GiB, or set XOA_HL_SLM_ALLOW_LOW_MEMORY=1 to install anyway." >&2
    exit 1
fi

id xoa-hl-slm >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --shell /sbin/nologin xoa-hl-slm
install -d -o root -g xoa-hl-slm -m 0750 "$STATE" "$STATE/models"
target="$STATE/models/$file"
if [ -f "$target" ] && echo "$sum  $target" | sha256sum --quiet -c 2>/dev/null; then
    echo "Model $file is present and verified."
else
    echo "Fetching $repo@$rev $file (about 1.3 GB)..."
    curl -fL --proto '=https' --retry 8 --retry-all-errors -C - -o "$target.part" "https://huggingface.co/$repo/resolve/$rev/$file"
    # A bad download stays as .part and is resumed or replaced by the next run.
    echo "$sum  $target.part" | sha256sum --quiet -c || { echo "Model digest mismatch: run again." >&2; mv -f "$target.part" "$target.bad"; exit 1; }
    mv -f "$target.part" "$target"
fi
chown root:xoa-hl-slm "$target"; chmod 0640 "$target"

key=$(sed -n 's/^LLAMA_API_KEY=//p' "$ENVF" 2>/dev/null || true)
[ -n "$key" ] || key=$(head -c 32 /dev/urandom | base64 | tr -d '\n=+/')
umask 027
cat > "$ENVF.new" << EOT
LLAMA_API_KEY=$key
XOA_HL_SLM_MODEL=$target
XOA_HL_SLM_NAME=$name
EOT
chown root:xoa-hl-slm "$ENVF.new"; chmod 0640 "$ENVF.new"; mv "$ENVF.new" "$ENVF"

# Point the assistant at the model unless the administrator already configured one.
python3 -I - "$CONFIG" "$name" << 'EOP'
import json, os, sys
path, name = sys.argv[1], sys.argv[2]
config = json.load(open(path))
if not config.get('slm'):
    config['slm'] = {'url': 'http://127.0.0.1:8766', 'model': name, 'key_file': '/etc/xoa-hl/slm.env', 'timeout': 120}
    with open(path + '.new', 'w') as stream:
        json.dump(config, stream, indent=2)
        stream.write('\n')
    os.chmod(path + '.new', 0o644)
    os.replace(path + '.new', path)
EOP

install -m 0644 "$SHARE/xoa-hl-slm.service" /etc/systemd/system/xoa-hl-slm.service
systemctl daemon-reload
echo "The language model is installed. Start it with: systemctl enable --now xoa-hl-slm"

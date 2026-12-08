#!/usr/bin/env bash
# Exercise the update path using a disposable Compose project and synthetic data.
set -euo pipefail
cd "$(dirname "$0")/.."
release="${1:?Usage: check-deploy.sh RELEASE_DIRECTORY}"
mkdir -p .test-data
sandbox=$(mktemp -d "$PWD/.test-data/deploy.XXXXXXXX")
mkdir -p "$sandbox/root/data/"{core,voice} "$sandbox/config"
sudo chown -R 10001:10001 "$sandbox/root/data"
cp deploy/stack.json.example "$sandbox/config/stack.json"
cat > "$sandbox/config/backend.env" <<EOF
IRIS_DEMO=1
IRIS_SECURE_COOKIE=0
IRIS_CONTACT_CENTER=1
IRIS_VOICE_TOKEN=${IRIS_E2E_VOICE_TOKEN:?Set the synthetic Voice token}
EOF

iris=(sudo "$(command -v python)" scripts/deploy.py --root "$sandbox/root")
"${iris[@]}" deploy "$release" --config "$sandbox/config"
curl -fsS "${IRIS_E2E_URL:?Set the local web URL}/api/openapi.json" >/dev/null

revision=$(<"$release/revision")
transfer_release() {
    tar -C "$release" -cf - -- revision compose.yaml image-ids images.tar.gz SHA256SUMS |
        sudo env "SSH_ORIGINAL_COMMAND=iris-deploy $1" "$(command -v python)" scripts/deploy.py \
            --root "$sandbox/root" receive --config "$sandbox/config"
}
before=$("${iris[@]}" status)
transfer_release "$revision"
if transfer_release '0000000000000000000000000000000000000000'; then
    echo 'The SSH receiver accepted a release for a different commit' >&2
    exit 1
fi
[[ "$("${iris[@]}" status)" == "$before" ]]

cp "$sandbox/config/backend.env" "$sandbox/backend-good.env"
printf 'IRIS_ASSIGNMENT_TIMEOUT_SECONDS=broken\n' >> "$sandbox/config/backend.env"
if "${iris[@]}" deploy "$release" --config "$sandbox/config"; then
    echo 'A release with an invalid Backend configuration passed its healthcheck' >&2
    exit 1
fi
curl -fsS "$IRIS_E2E_URL/api/openapi.json" >/dev/null
"${iris[@]}" status | python -c 'import json, sys; assert "pending" not in json.load(sys.stdin)'

cp "$sandbox/backend-good.env" "$sandbox/config/backend.env"
printf 'IRIS_ASSIGNMENT_TIMEOUT_SECONDS=45\n' >> "$sandbox/config/backend.env"
"${iris[@]}" deploy "$release" --config "$sandbox/config"
"${iris[@]}" rollback
"${iris[@]}" status | python -c 'import json, sys; s = json.load(sys.stdin); assert s["current"]["config"] != s["previous"]["config"]'
curl -fsS "$IRIS_E2E_URL/api/openapi.json" >/dev/null
sudo find "$sandbox/root/backups" -name core.sqlite3 -print -quit | grep -q .

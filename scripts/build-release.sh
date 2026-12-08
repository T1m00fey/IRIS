#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
revision=$(git rev-parse HEAD)
output="${1:?Usage: build-release.sh OUTPUT_DIRECTORY}"
mkdir -p "$output"
output=$(cd "$output" && pwd)

context=$(mktemp -d)
trap 'rm -rf -- "$context"' EXIT
git archive HEAD .dockerignore backend/app voice/app deploy contracts/examples/queued-call.json | tar -x -C "$context"
mkdir -p "$context/frontend"
cp -a frontend/dist "$context/frontend/dist"

images=()
for service in backend frontend voice; do
    image="iris-$service:$revision"
    docker build --platform linux/amd64 --file "$context/deploy/Dockerfile" --target "$service" \
        --label "org.opencontainers.image.revision=$revision" --tag "$image" "$context"
    images+=("$image")
done

docker image save "${images[@]}" | gzip -n > "$output/images.tar.gz"
cp "$context/deploy/compose.yaml" "$output/compose.yaml"
printf '%s\n' "$revision" > "$output/revision"
docker image inspect --format '{{.Id}}' "${images[@]}" > "$output/image-ids"
(cd "$output" && sha256sum revision compose.yaml image-ids images.tar.gz > SHA256SUMS)

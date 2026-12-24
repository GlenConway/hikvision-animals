#!/usr/bin/env bash
# Build the image, check it, and push it to kcr. Run on docker4, where the registry is at localhost:5000:
# Cloudflare, in front of kcr.kinsac.com, refuses layers this large (413).
# Usage, from a clone of this repo: git pull && sudo ./build-image.sh [version]
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

if [[ -n "$(git status --porcelain)" ]]; then
  echo "Uncommitted changes. Commit or discard them, so the image matches a commit." >&2
  exit 1
fi

VERSION="${1:-$(date -u +%Y%m%d%H%M)-$(git rev-parse --short HEAD)}"
REPO="${PUSH_REPO:-localhost:5000/hikvision-animals}"

echo "==> Building $VERSION"
# cu126 with PyTorch 2.14 is the last pair that runs on docker3's GTX 1070. It also works without a graphics card.
docker build --pull -t "$REPO:$VERSION" --build-arg TORCH_INDEX="${TORCH_INDEX:-https://download.pytorch.org/whl/cu126}" .

echo "==> Checking the image before it is pushed"
docker run --rm --network none --entrypoint python "$REPO:$VERSION" -c '
import torch
from hikanimals import web, worker
from hikanimals.detect import Detector
archs = torch.cuda.get_arch_list()
# A GTX 1070 is sm_61, and also runs code built for sm_60.
assert {"sm_60", "sm_61"} & set(archs) or "+cpu" in torch.__version__, f"this PyTorch does not support a GTX 1070: {archs}"
Detector()
print("ok  PyTorch", torch.__version__, "and both models load without a network")'

echo "==> Pushing $REPO:$VERSION and :latest (served as kcr.kinsac.com/hikvision-animals)"
docker tag "$REPO:$VERSION" "$REPO:latest"
docker push "$REPO:$VERSION"
docker push "$REPO:latest"
docker image rm "$REPO:$VERSION"
docker image prune -f

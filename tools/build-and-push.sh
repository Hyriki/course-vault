#!/usr/bin/env bash
# Build both images on a Mac (Apple Silicon builds ARM64 natively, matching the Graviton tasks) and push to ECR.
# Usage: tools/build-and-push.sh [tag]     (default tag: current git commit)
set -euo pipefail
cd "$(dirname "$0")/.."
TAG="${1:-$(git rev-parse --short HEAD)}"
REGION="${AWS_REGION:-ap-southeast-2}"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
REGISTRY="${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com"
PLATFORM="${PLATFORM:-linux/arm64}"
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY"
for name in app media; do
  IMAGE="${REGISTRY}/coursevault-${name}:${TAG}"
  docker build --platform "$PLATFORM" --provenance=false -f "docker/Dockerfile.${name}" -t "$IMAGE" .
  docker push "$IMAGE"
done
echo "Pushed tag ${TAG}. Deploy with:  cd infra/terraform && terraform apply -var image_tag=${TAG}"

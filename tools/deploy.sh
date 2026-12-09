#!/usr/bin/env bash
# Roll out an image tag that is already in ECR: new task-definition revision per component,
# then a rolling update of the services (circuit breaker rolls back a bad web deploy).
# The scheduler and "Scan now" always use the latest crawler revision.
# Usage: tools/deploy.sh <tag>
set -euo pipefail
TAG="$1"; NAME="${NAME:-coursevault}"; REGION="${AWS_REGION:-ap-southeast-2}"
export AWS_REGION="$REGION"
for family in web stream crawler downloader media; do
  repo="${NAME}-app"; [ "$family" = media ] && repo="${NAME}-media"
  td=$(aws ecs describe-task-definition --task-definition "${NAME}-${family}" --query taskDefinition --output json)
  new=$(echo "$td" | jq --arg tag "$TAG" --arg repo "$repo" '
    .containerDefinitions |= map(.image = ((.image | split("/")[0]) + "/" + $repo + ":" + $tag))
    | del(.taskDefinitionArn, .revision, .status, .requiresAttributes, .compatibilities, .registeredAt, .registeredBy)')
  arn=$(aws ecs register-task-definition --cli-input-json "$new" --query taskDefinition.taskDefinitionArn --output text)
  echo "registered $arn"
  if [ "$family" != crawler ]; then
    aws ecs update-service --cluster "$NAME" --service "$family" --task-definition "$arn" --query service.serviceName --output text
  fi
done
aws ecs wait services-stable --cluster "$NAME" --services web stream
echo "web and stream are stable on ${TAG}"

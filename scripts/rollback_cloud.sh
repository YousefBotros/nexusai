#!/usr/bin/env bash
# One-command rollback (P10-05). Points an environment's services back at the revisions an
# earlier release deployed, and its worker at that release's image. Nothing is rebuilt; the
# services take seconds because their old revisions are still deployed, tagged sha-<commit>.
#
#   scripts/rollback_cloud.sh <staging|prod> --list        # releases still deployed
#   scripts/rollback_cloud.sh <staging|prod> <commit sha>  # roll back to that release
#
# Needs gcloud, signed in as someone allowed to deploy, and GCP_PROJECT_ID (GCP_REGION
# defaults to us-central1). The database is not rolled back: migrations are written so the
# previous release keeps working (docs/deployment.md). Every check runs before the first
# change, so a rollback that cannot complete changes nothing.
set -euo pipefail

usage() { echo "usage: $0 <staging|prod> <--list|40-character commit sha>" >&2; exit 2; }
[ $# -eq 2 ] || usage
env=$1
target=$2
case "$env" in staging | prod) ;; *) usage ;; esac
project=${GCP_PROJECT_ID:?set GCP_PROJECT_ID}
region=${GCP_REGION:-us-central1}
where=(--project "$project" --region "$region")

present() {
  gcloud run services describe "nexusai-$1-$env" "${where[@]}" --format 'value(metadata.name)' \
    >/dev/null 2>&1
}
tags() {
  gcloud run services describe "nexusai-$1-$env" "${where[@]}" --format 'value(status.traffic[].tag)' \
    | tr -s ';,' '\n' | sed '/^$/d'
}

services=()
for name in api ui mock-erp; do
  if present "$name"; then services+=("$name"); fi
done
[ "${#services[@]}" -gt 0 ] || { echo "no NexusAI services in $env ($project, $region)" >&2; exit 1; }

if [ "$target" = --list ]; then
  tags api
  exit 0
fi
[[ "$target" =~ ^[0-9a-f]{40}$ ]] || usage
tag="sha-${target:0:7}"

for name in "${services[@]}"; do
  if ! tags "$name" | grep -qx "$tag"; then
    echo "nexusai-$name-$env has no revision tagged $tag: nothing was changed" >&2
    exit 1
  fi
done
worker_image="$region-docker.pkg.dev/$project/nexusai/worker:$target"
if ! gcloud artifacts docker images describe "$worker_image" --project "$project" \
  --format 'value(image_summary.digest)' >/dev/null 2>&1; then
  echo "the worker image for $tag is no longer in the registry: nothing was changed" >&2
  exit 1
fi

for name in "${services[@]}"; do
  gcloud run services update-traffic "nexusai-$name-$env" "${where[@]}" --to-tags "$tag=100" --quiet
  echo "rollback: nexusai-$name-$env now serves $tag"
done
gcloud run worker-pools deploy "nexusai-worker-$env" "${where[@]}" \
  --image "$worker_image" --quiet
echo "rollback: nexusai-worker-$env runs $tag"
echo "rollback: $env is on $tag"

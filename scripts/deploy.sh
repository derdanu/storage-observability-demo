#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
if (( $# < 3 || $# > 4 )); then
  echo 'Usage: scripts/deploy.sh SUBSCRIPTION RESOURCE_GROUP REGION [VIEWER_GROUP_OBJECT_ID]' >&2
  exit 2
fi
subscription=$1 rg=$2 region=$3 viewer=${4:-}
export AZURE_CORE_ONLY_SHOW_ERRORS=true
az account set --subscription "$subscription"
# Verify the caller and toolchain before creating any Azure resources.
az account show --query '{subscription:id, tenant:tenantId}' -o json
az bicep build --file infra/main.bicep --stdout >/dev/null
az bicep build --file infra/worker.bicep --stdout >/dev/null
az group create --name "$rg" --location "$region" --output none
main_args=(--resource-group "$rg" --name storage-observability-foundation --template-file infra/main.bicep
           --parameters "location=$region" "viewerPrincipalId=$viewer")
az deployment group what-if "${main_args[@]}" --no-pretty-print
foundation=$(az deployment group create "${main_args[@]}" --query properties.outputs --output json)
output() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]]["value"])' "$1" <<< "$foundation"; }
registry=$(output registryName)
server=$(output registryLoginServer)
# Unique tag prevents concurrent builds or a re-run from changing the selected digest.
tag="$(git rev-parse --short HEAD 2>/dev/null || echo local)-$(python3 -c 'import uuid; print(uuid.uuid4().hex[:12])')"
az acr build --registry "$registry" --image "storage-simulator:$tag" --file Dockerfile --platform linux/amd64 .
digest=$(az acr repository show --name "$registry" --image "storage-simulator:$tag" --query digest --output tsv)
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]] || { echo 'Registry did not return a valid image digest' >&2; exit 1; }
worker_args=(--resource-group "$rg" --name storage-observability-worker --template-file infra/worker.bicep
  --parameters "location=$region" "imageRepository=storage-simulator" "imageDigest=$digest" "registryLoginServer=$server"
  "identityId=$(output identityId)" "identityClientId=$(output identityClientId)" "environmentId=$(output environmentId)"
  "applicationInsightsName=$(output applicationInsightsName)" "blobEndpoint=$(output blobEndpoint)"
  "fileEndpoint=$(output fileEndpoint)" "queueEndpoint=$(output queueEndpoint)" "tableEndpoint=$(output tableEndpoint)"
  "intervalSeconds=${DEMO_INTERVAL_SECONDS:-60}" "queueCap=${DEMO_QUEUE_CAP:-32}"
  "burstsEnabled=${DEMO_BURSTS:-true}")
az deployment group what-if "${worker_args[@]}" --no-pretty-print
az deployment group create "${worker_args[@]}" --query properties.outputs --output json
printf '%s\n' 'Storage account and workspace for verification:'
storage_id=$(output storageAccountId)
app_insights_id="${storage_id%%/providers/*}/providers/Microsoft.Insights/components/$(output applicationInsightsName)"
printf 'Storage account: %s\nWorkspace: %s\nApplication Insights: %s\n' "$storage_id" "$(output workspaceId)" "$app_insights_id"

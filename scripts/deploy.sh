#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
if (( $# < 3 || $# > 4 )); then
  echo 'Usage: scripts/deploy.sh SUBSCRIPTION RESOURCE_GROUP REGION [VIEWER_GROUP_OBJECT_ID]' >&2
  exit 2
fi
subscription=$1 rg=$2 region=$3 viewer=${4:-}
compute=${DEMO_COMPUTE:-aca}
wave_schedule=${DEMO_WAVE_SCHEDULE:-fixed}
case "$wave_schedule" in
  fixed|shuffled) ;;
  *) printf 'Invalid DEMO_WAVE_SCHEDULE: %s (expected fixed or shuffled)\n' "$wave_schedule" >&2; exit 2 ;;
esac
worker_name=storage-observability-worker
case "$compute" in
  aca) worker_template=infra/worker.bicep; deploy_aca=true; other_type=Microsoft.ContainerInstance/containerGroups ;;
  aci) worker_template=infra/worker-aci.bicep; deploy_aca=false; other_type=Microsoft.App/containerApps ;;
  *) printf 'Invalid DEMO_COMPUTE: %s (expected aca or aci)\n' "$compute" >&2; exit 2 ;;
esac
export AZURE_CORE_ONLY_SHOW_ERRORS=true
az account set --subscription "$subscription"
# Verify the caller and toolchain before creating any Azure resources.
az account show --query '{subscription:id, tenant:tenantId}' -o json
az bicep build --file infra/main.bicep --stdout >/dev/null
az bicep build --file "$worker_template" --stdout >/dev/null
group_exists=$(az group exists --name "$rg" --output tsv)
[[ $group_exists == true || $group_exists == false ]] || { echo 'Unexpected resource group lookup result' >&2; exit 1; }
if [[ $group_exists == true ]]; then
  other_worker=$(az resource list --resource-group "$rg" --resource-type "$other_type" \
    --name "$worker_name" --query '[].id' --output tsv)
  if [[ -n "$other_worker" ]]; then
    printf 'An opposite compute worker already exists in %s: %s\n' "$rg" "$other_worker" >&2
    echo 'Use a new demo resource group, or remove only the old worker before switching. No resources were changed.' >&2
    exit 1
  fi
fi
az group create --name "$rg" --location "$region" --output none
main_args=(--resource-group "$rg" --name storage-observability-foundation --template-file infra/main.bicep
           --parameters "location=$region" "viewerPrincipalId=$viewer" "deployContainerApps=$deploy_aca")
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
worker_args=(--resource-group "$rg" --name "$worker_name" --template-file "$worker_template"
  --parameters "location=$region" "imageRepository=storage-simulator" "imageDigest=$digest" "registryLoginServer=$server"
  "identityId=$(output identityId)" "identityClientId=$(output identityClientId)"
  "applicationInsightsName=$(output applicationInsightsName)" "blobEndpoint=$(output blobEndpoint)"
  "fileEndpoint=$(output fileEndpoint)" "queueEndpoint=$(output queueEndpoint)" "tableEndpoint=$(output tableEndpoint)"
  "intervalSeconds=${DEMO_INTERVAL_SECONDS:-60}" "queueCap=${DEMO_QUEUE_CAP:-32}"
  "burstsEnabled=${DEMO_BURSTS:-true}" "waveSchedule=$wave_schedule")
if [[ $compute == aca ]]; then
  worker_args+=("appName=$worker_name" "environmentId=$(output environmentId)")
else
  worker_args+=("workerName=$worker_name")
fi
az deployment group what-if "${worker_args[@]}" --no-pretty-print
az deployment group create "${worker_args[@]}" --query properties.outputs --output json
storage_id=$(output storageAccountId)
workspace_id=$(output workspaceId)
app_insights_id="${storage_id%%/providers/*}/providers/Microsoft.Insights/components/$(output applicationInsightsName)"
printf '\nCopy and paste this block from the repository root after logs arrive:\n\n'
printf 'STORAGE_ACCOUNT_ID=%q\nWORKSPACE_ID=%q\nAPPLICATION_INSIGHTS_ID=%q\n\n' \
  "$storage_id" "$workspace_id" "$app_insights_id"
printf '%s\n' 'python3 scripts/verify.py "$STORAGE_ACCOUNT_ID" --workspace-id "$WORKSPACE_ID" \' \
  '  --application-insights-id "$APPLICATION_INSIGHTS_ID"'

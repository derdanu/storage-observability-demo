# Azure Storage Observability demo

A fully scripted Bicep deployment of a dedicated `StorageV2` account, Azure Monitor and Log Analytics, workspace-based Application Insights, and a 24/7 traffic worker on Azure Container Apps (default) or Azure Container Instances. .

## Deploy

Prerequisites: Bash, Python 3, a current Azure CLI with Bicep, and access to a **dedicated** Azure resource group (or permissions to create it). The deployment identity needs ARM deployment and role-assignment write permissions, ACR build task permissions, and permission to read the image digest (e.g. `AcrPull`). Ensure `Microsoft.Storage`, `Microsoft.ContainerRegistry`, `Microsoft.ManagedIdentity`, `Microsoft.OperationalInsights`, and `Microsoft.Insights` are registered, plus `Microsoft.App` for Container Apps or `Microsoft.ContainerInstance` for ACI. Use an Azure public cloud region that supports your selected compute service and the required storage and monitoring features. This deploys billable resources.

From the repository root, run the following in Bash. Copy your subscription ID from the account list into `SUBSCRIPTION_ID` before running the deployment command.

```bash
az login
az account list --query "[].{Name:name,SubscriptionId:id}" -o table
az bicep install

SUBSCRIPTION_ID="<your-subscription-id>"
DEMO_RESOURCE_GROUP="rg-storage-observability-demo"
AZURE_REGION="eastus"  # Change to an Azure region your subscription allows

bash scripts/deploy.sh "$SUBSCRIPTION_ID" "$DEMO_RESOURCE_GROUP" "$AZURE_REGION"
```

Optional: pass a Microsoft Entra group object ID as the fourth argument to grant that group Monitoring Reader access on the demo storage account.

If Bash in WSL reports `set: pipefail: invalid option name`, an older Windows checkout may have CRLF line endings. Run `sed -i 's/\r$//' scripts/deploy.sh`, then retry the deployment command. Git is configured to keep shell scripts in LF format for new checkouts.

The script compiles the foundation and selected worker templates, runs `what-if` for both deployment stages, creates the foundation, builds the worker in ACR, and deploys a single no-ingress replica pinned to an image digest. It prints a copy-and-paste Bash block that sets the resource IDs and runs telemetry verification. Subsequent runs reuse the foundation and deploy a newly built image; old ACR images remain until purged or the demo resource group is deleted. Set `DEMO_INTERVAL_SECONDS` (15–300; default 60) when invoking the script to adjust cadence, `DEMO_QUEUE_CAP` (1–64; default 32) to adjust the enqueue threshold, or `DEMO_BURSTS=false` for steady traffic.

The registry and storage endpoints are network-public but require authentication; the container app has no ingress. Anonymous blob access and Storage Shared Key are disabled. The worker uses one managed identity for ACR and all storage data operations, including Azure Files over FileREST with `backup` request intent and a privileged data role scoped to the demo share. If private networking is mandatory, do not deploy this baseline as-is.

### Optional: Azure Container Instances

Set `DEMO_COMPUTE=aci` to run a single Linux container group with automatic restarts, no inbound endpoint, 1 vCPU, and 1 GB of memory. ACI is billed for the requested compute while running. Leave the switch unset or set it to `aca` to use Container Apps Consumption.

```bash
DEMO_COMPUTE=aci bash scripts/deploy.sh "$SUBSCRIPTION_ID" "$DEMO_RESOURCE_GROUP" "$AZURE_REGION"
```

A fresh ACI deployment skips the Container Apps environment. The image build, managed identity, storage diagnostics, Blob metrics, and Application Insights stay the same. ACI console output is available via `az container logs --resource-group "$DEMO_RESOURCE_GROUP" --name storage-observability-worker`; ACI-specific console and event logs are not routed to Log Analytics by this template. The four storage log tables still are.

For an existing demo, use a different resource group or explicitly remove **only the old worker** before switching. The script refuses to deploy if the other worker type already exists in the same group, even if stopped. It never removes resources on its own. If switching in place, keep the same region and pass the same viewer group argument if you use one. Run only one deployment at a time per resource group.

## What the simulator does

| Resource | Traffic |
| --- | --- |
| `demo-ingest` | Writes batches of small blobs, lists and verifies downloads, and prunes earlier slots. |
| `demo-downloads` | Read-heavy traffic on a fixed set of medium blobs, with a rotating set of uploads and deletes. |
| `demo-archive` | Larger, less frequent uploads and longer-lived rolling slots. Despite its name, it uses the Hot tier. |
| `demo-scratch` | Creates a separate temporary container, exercises a checksum round trip, and deletes it about once an hour. |
| `demo-jobs` | Enqueues ingest work, checks depth, peeks, receives, and acknowledges by deleting messages. TTL: 15 minutes; the default enqueue threshold is 32 messages using Azure's approximate depth. |
| `DemoJobStatus` | Upserts queued, processing, and completed status, reads job state, and deletes old or short-lived entries. |
| `demo-reports` | Writes, reads, validates, lists, and deletes small reports via FileREST. |

Persistent blob seed counts differ (32, 12, 4), and file sizes differ, so count and capacity show distinct patterns. Blob, File, and Table rolling data use fixed slots and seeded names, so they cannot grow indefinitely even across restarts. A Blob lifecycle rule provides secondary cleanup on transient paths only. The worker runs a bounded burst during minutes 10–14 of every UTC hour. It uses no input data from outside the demo. Queue and Table status are illustrative, not a production-grade transaction protocol.

### Blob capacity and count waves

Each persistent container also has its own set of demo-only `capacity-wave/` blobs. The worker changes both their count and size in staggered three-hour phases on a repeating 12-hour UTC cycle. During a downswing it deletes slots instead of only overwriting objects. This makes both hourly **Container Blob Capacity** and **Container Blob Count** move while normal four-service traffic continues. Use a 24-hour chart with hourly granularity to see the cycle.

| Container | Extra blobs | Extra live capacity |
| --- | ---: | ---: |
| `demo-ingest` | 40–240 | 5–120 MiB |
| `demo-downloads` | 30–160 | 7.5–120 MiB |
| `demo-archive` | 20–120 | 20–360 MiB |

These are additions to the original workload, bounded to 520 live blobs and 600 MiB across all three containers. Phase changes are spread across ticks, with at most 40 wave uploads or deletes per container per tick. The larger waves increase Blob transactions and log volume. The `capacity-wave/` prefix is reserved for the worker. Soft delete or versioning, if enabled separately, can delay the fall in reported count and capacity because the platform metrics include retained objects and versions.

The default schedule is fixed. To vary the timing, set `DEMO_WAVE_SCHEDULE=shuffled` when deploying (works with either compute backend):

```bash
DEMO_COMPUTE=aci DEMO_WAVE_SCHEDULE=shuffled bash scripts/deploy.sh \
  "$SUBSCRIPTION_ID" "$DEMO_RESOURCE_GROUP" "$AZURE_REGION"
```

In shuffled mode, each container progresses through the same four size/count targets, but each phase lasts **2–4 hours**. The timings are derived independently for each container and 12-hour UTC cycle from a stable seed, so restarting the worker does not reset them. The 520-blob / 600 MiB limits and normal storage traffic stay unchanged. Set `DEMO_WAVE_SCHEDULE=fixed` or omit it on redeploy to restore the three-hour phases.

## Observe and verify

1. **Logs:** The four service-level diagnostic settings send `StorageRead`, `StorageWrite`, and `StorageDelete` into `StorageBlobLogs`, `StorageFileLogs`, `StorageQueueLogs`, and `StorageTableLogs`. These tables materialize on first ingestion in the dedicated workspace on the **Analytics** plan. Do not switch them to Basic or Auxiliary. Storage-only or Event Hubs-only diagnostics do not satisfy the log data-source requirement.
2. **Resource-context access:** In the portal, the signed-in user selects the **storage account**, not the workspace. Use the same Azure Monitor data-source identity when testing outside the portal. The workspace allows resource permissions; a `Monitoring Reader` role at the demo account is available for the optional viewer group. Resource-context queries need no worker identity and no storage data role.
3. **Metrics:** Read standard platform metrics from Azure Monitor Metrics. The Bicep `ContainerLevelCapacityMetrics` rule enables `ContainerUsedSize` and `ContainerBlobCount` only for `demo-ingest`, `demo-downloads`, and `demo-archive`. Query the **storage account** metric namespace, split by `ContainerName`, at hourly granularity. These metrics are billed and aren't available via diagnostic-settings export. Allow up to six hours for enablement to propagate. [Microsoft Learn](https://learn.microsoft.com/azure/storage/blobs/blob-storage-advanced-platform-metrics)
4. **Worker APM:** Application Insights receives sampled dependency spans and worker metrics for calls, duration, bytes, and cycle heartbeat (`demo.worker.cycles`). Blob operation telemetry is labelled with the blob container name; resource metrics and application telemetry are separate.

After traffic and logs have had time to arrive, paste the verification block printed by the deployment script into Bash from the repository root. First run it as a deployment operator. Then run the log-only test as a viewer to exercise the exact resource-context path without workspace access:

```bash
python3 scripts/verify.py "$STORAGE_ACCOUNT_ID" --workspace-id "$WORKSPACE_ID" \
  --application-insights-id "$APPLICATION_INSIGHTS_ID"
python3 scripts/verify.py "$STORAGE_ACCOUNT_ID" --metrics  # after hourly series appear
python3 scripts/verify.py "$STORAGE_ACCOUNT_ID"           # signed in as the viewer
```

The verifier is read-only. It checks successful read/write/delete records rather than merely the existence of tables. If a query has no rows, allow for ingestion delay and inspect the worker's console/system logs and identity assignments before retrying. Run a 24-hour soak test for heartbeat continuity, restart recovery, bounded data, and actual costs before raising the traffic rate.

For portal investigation, select the storage account and run, for example:

```kusto
StorageBlobLogs
| where TimeGenerated > ago(2h)
| summarize Requests=count(), P95Ms=percentile(DurationMs, 95) by OperationName, StatusCode
| order by Requests desc
```

## Local checks and teardown

```bash
PYTHONPATH=worker python3 -m unittest discover -s tests -v
bash -n scripts/deploy.sh
az bicep build --file infra/main.bicep --stdout >/dev/null
az bicep build --file infra/worker.bicep --stdout >/dev/null
az bicep build --file infra/worker-aci.bicep --stdout >/dev/null
```

To stop all billable demo resources, first confirm the resource group contains **only** demo resources, then run `az group delete --subscription "$SUBSCRIPTION_ID" --name "$DEMO_RESOURCE_GROUP"`. This deletes the storage, ACR, worker, monitoring resources, and demo data. The validation workflow on GitHub does not deploy to Azure.

## Debug the traffic generator in Application Insights

In the Azure portal, open **Logs** on the demo's **Log Analytics workspace**. Replace `<application-insights-name>` in each query with the name at the end of the Application Insights resource ID printed by `deploy.sh`.

### Worker startup and error logs

```kusto
AppTraces
| where TimeGenerated > ago(2h)
| where _ResourceId endswith "/components/<application-insights-name>"
| project TimeGenerated, SeverityLevel, Message
| order by TimeGenerated desc
```

A healthy worker may only show `Storage simulator initialized`. Successful operations aren't logged individually.

### Sampled storage calls by service

```kusto
AppDependencies
| where TimeGenerated > ago(2h)
| where _ResourceId endswith "/components/<application-insights-name>"
| extend Service = tostring(Properties["storage.service"])
| where isnotempty(Service)
| summarize SampledCalls = count() by Service, bin(TimeGenerated, 5m)
| order by TimeGenerated desc
```

These are sampled Application Insights calls, not exact transaction counts. Neither query depends on Blob Advanced Platform Metrics.

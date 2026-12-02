targetScope = 'resourceGroup'

param location string = resourceGroup().location

param workerName string = 'storage-observability-worker'

@description('Full resource ID of the user-assigned managed identity.')
param identityId string

param identityClientId string
param registryLoginServer string
param imageRepository string = 'storage-simulator'

@description('Immutable OCI image digest in sha256:<64 hex characters> form.')
@minLength(71)
@maxLength(71)
param imageDigest string

param blobEndpoint string
param fileEndpoint string
param queueEndpoint string
param tableEndpoint string

@description('Name of the workspace-based Application Insights component in this resource group.')
param applicationInsightsName string

@minValue(15)
@maxValue(300)
param intervalSeconds int = 60

@minValue(1)
@maxValue(64)
param queueCap int = 32

param burstsEnabled bool = true

@allowed(['fixed', 'shuffled'])
param waveSchedule string = 'fixed'

resource appInsights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: applicationInsightsName
}

var workerSettings = {
  STORAGE_BLOB_URL: blobEndpoint
  STORAGE_FILE_URL: fileEndpoint
  STORAGE_QUEUE_URL: queueEndpoint
  STORAGE_TABLE_URL: tableEndpoint
  AZURE_CLIENT_ID: identityClientId
  DEMO_INTERVAL_SECONDS: string(intervalSeconds)
  DEMO_QUEUE_CAP: string(queueCap)
  DEMO_BURSTS: string(burstsEnabled)
  DEMO_WAVE_SCHEDULE: waveSchedule
}

var plainEnvironment = [for setting in items(workerSettings): {
  name: setting.key
  value: setting.value
}]

resource worker 'Microsoft.ContainerInstance/containerGroups@2023-05-01' = {
  name: workerName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identityId}': {}
    }
  }
  properties: {
    osType: 'Linux'
    restartPolicy: 'Always'
    // No ipAddress or ports: this worker only makes outbound requests.
    imageRegistryCredentials: [
      {
        server: registryLoginServer
        identity: identityId
      }
    ]
    containers: [
      {
        name: 'worker'
        properties: {
          image: '${registryLoginServer}/${imageRepository}@${imageDigest}'
          resources: {
            requests: {
              cpu: 1
              memoryInGB: 1
            }
          }
          environmentVariables: concat(
            plainEnvironment,
            [
              {
                name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
                secureValue: appInsights.properties.ConnectionString
              }
            ]
          )
        }
      }
    ]
  }
}

output containerGroupName string = worker.name
output workerId string = worker.id

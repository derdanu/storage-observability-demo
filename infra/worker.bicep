targetScope = 'resourceGroup'

@description('Use the same region as the Container Apps environment.')
param location string = resourceGroup().location

param appName string = 'storage-observability-worker'

@description('Full resource ID of the Container Apps environment.')
param environmentId string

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

resource worker 'Microsoft.App/containerApps@2025-07-01' = {
  name: appName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identityId}': {}
    }
  }
  properties: {
    environmentId: environmentId
    workloadProfileName: 'Consumption'
    configuration: {
      // Omit ingress: the worker generates outbound traffic only.
      activeRevisionsMode: 'Single'
      registries: [
        {
          server: registryLoginServer
          identity: identityId
        }
      ]
      secrets: [
        {
          name: 'app-insights-connection-string'
          value: appInsights.properties.ConnectionString
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'worker'
          image: '${registryLoginServer}/${imageRepository}@${imageDigest}'
          resources: {
            cpu: json('0.25')
            memory: '0.5Gi'
          }
          env: [
            {
              name: 'STORAGE_BLOB_URL'
              value: blobEndpoint
            }
            {
              name: 'STORAGE_FILE_URL'
              value: fileEndpoint
            }
            {
              name: 'STORAGE_QUEUE_URL'
              value: queueEndpoint
            }
            {
              name: 'STORAGE_TABLE_URL'
              value: tableEndpoint
            }
            {
              name: 'AZURE_CLIENT_ID'
              value: identityClientId
            }
            {
              name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
              secretRef: 'app-insights-connection-string'
            }
            {
              name: 'DEMO_INTERVAL_SECONDS'
              value: string(intervalSeconds)
            }
            {
              name: 'DEMO_QUEUE_CAP'
              value: string(queueCap)
            }
            {
              name: 'DEMO_BURSTS'
              value: string(burstsEnabled)
            }
            {
              name: 'DEMO_WAVE_SCHEDULE'
              value: waveSchedule
            }
          ]
        }
      ]
      scale: {
        minReplicas: 1
        maxReplicas: 1
      }
    }
  }
}

output workerName string = worker.name
output workerId string = worker.id

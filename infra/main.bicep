targetScope = 'resourceGroup'

@description('Azure region for the demo resources.')
param location string = resourceGroup().location

@description('Lowercase alphanumeric prefix for demo resource names.')
@minLength(1)
@maxLength(11)
param namePrefix string = 'stobs'

@description('Optional Microsoft Entra group object ID for Storage resource-context monitoring. No workspace role is granted.')
param viewerPrincipalId string = ''

@description('Deploy the Container Apps environment only when using Container Apps as the worker host.')
param deployContainerApps bool = true

var uniqueSuffix = uniqueString(resourceGroup().id)
var resourceNameStem = '${namePrefix}-${uniqueSuffix}'
var containerNames = [
  'demo-ingest'
  'demo-downloads'
  'demo-archive'
]
var fileShareName = 'demo-reports'
var storageLogs = [for category in ['StorageRead', 'StorageWrite', 'StorageDelete']: {
  category: category
  enabled: true
}]

var blobContributor = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
var queueContributor = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '974c5e8b-45b9-4653-ba55-5f855dd0fb88')
var tableContributor = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3')
var filesContributor = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '69566ab7-960f-475b-8e7c-b3118f30c6bd')
var acrPull = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d')
var monitoringReader = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '43d0d8ad-25c7-4714-9337-8ba259a9fe05')

resource storage 'Microsoft.Storage/storageAccounts@2025-01-01' = {
  name: '${namePrefix}${uniqueSuffix}'
  location: location
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' = {
  parent: storage
  name: 'default'
  properties: {}
}

resource blobContainers 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = [for containerName in containerNames: {
  parent: blobService
  name: containerName
  properties: {
    publicAccess: 'None'
  }
}]

resource fileService 'Microsoft.Storage/storageAccounts/fileServices@2025-01-01' = {
  parent: storage
  name: 'default'
  properties: {}
}

resource reportShare 'Microsoft.Storage/storageAccounts/fileServices/shares@2025-01-01' = {
  parent: fileService
  name: fileShareName
  properties: {
    shareQuota: 1
  }
}

resource queueService 'Microsoft.Storage/storageAccounts/queueServices@2025-01-01' = {
  parent: storage
  name: 'default'
  properties: {}
}

resource jobsQueue 'Microsoft.Storage/storageAccounts/queueServices/queues@2025-01-01' = {
  parent: queueService
  name: 'demo-jobs'
  properties: {}
}

resource tableService 'Microsoft.Storage/storageAccounts/tableServices@2025-01-01' = {
  parent: storage
  name: 'default'
  properties: {}
}

resource jobsTable 'Microsoft.Storage/storageAccounts/tableServices/tables@2025-01-01' = {
  parent: tableService
  name: 'DemoJobStatus'
  properties: {}
}

// Secondary cleanup for transient demo objects only; seed/ blobs are not matched.
resource lifecycle 'Microsoft.Storage/storageAccounts/managementPolicies@2025-01-01' = {
  parent: storage
  name: 'default'
  properties: {
    policy: {
      rules: [
        {
          name: 'expire-demo-transient-blobs'
          type: 'Lifecycle'
          enabled: true
          definition: {
            filters: {
              blobTypes: ['blockBlob']
              prefixMatch: map(containerNames, containerName => '${containerName}/rolling/')
            }
            actions: {
              baseBlob: {
                delete: {
                  daysAfterModificationGreaterThan: 2
                }
              }
            }
          }
        }
      ]
    }
  }
}

resource capacityMetrics 'Microsoft.Storage/storageAccounts/advancedPlatformMetrics@2026-04-01' = {
  parent: storage
  name: 'ContainerLevelCapacityMetrics'
  properties: {
    enabled: true
    ruleConfig: {
      filterType: 'ContainerListFilter'
      filterValues: containerNames
    }
  }
  dependsOn: [blobContainers]
}

resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${resourceNameStem}-logs'
  location: location
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: 30
    features: {
      enableLogAccessUsingOnlyResourcePermissions: true
    }
  }
}

// Resource-specific tables are created on first ingestion using the default Analytics plan.
resource blobDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'storage-resource-logs'
  scope: blobService
  properties: {
    workspaceId: workspace.id
    logAnalyticsDestinationType: 'Dedicated'
    logs: storageLogs
  }
}

resource fileDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'storage-resource-logs'
  scope: fileService
  properties: {
    workspaceId: workspace.id
    logAnalyticsDestinationType: 'Dedicated'
    logs: storageLogs
  }
}

resource queueDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'storage-resource-logs'
  scope: queueService
  properties: {
    workspaceId: workspace.id
    logAnalyticsDestinationType: 'Dedicated'
    logs: storageLogs
  }
}

resource tableDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'storage-resource-logs'
  scope: tableService
  properties: {
    workspaceId: workspace.id
    logAnalyticsDestinationType: 'Dedicated'
    logs: storageLogs
  }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: '${resourceNameStem}-appinsights'
  location: location
  kind: 'other'
  properties: {
    Application_Type: 'other'
    WorkspaceResourceId: workspace.id
  }
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${resourceNameStem}-worker'
  location: location
}

resource registry 'Microsoft.ContainerRegistry/registries@2025-11-01' = {
  name: '${namePrefix}${uniqueSuffix}acr'
  location: location
  sku: {
    name: 'Basic'
  }
  properties: {
    adminUserEnabled: false
    anonymousPullEnabled: false
    // Basic serves authenticated traffic over the public endpoint, not Private Link.
    publicNetworkAccess: 'Enabled'
    roleAssignmentMode: 'LegacyRegistryPermissions'
    policies: {
      azureADAuthenticationAsArmPolicy: {
        status: 'enabled'
      }
    }
  }
}

resource acaEnvironment 'Microsoft.App/managedEnvironments@2025-07-01' = if (deployContainerApps) {
  name: '${resourceNameStem}-env'
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'azure-monitor'
    }
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
  }
}

resource environmentDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (deployContainerApps) {
  name: 'container-app-logs'
  scope: acaEnvironment
  properties: {
    workspaceId: workspace.id
    logAnalyticsDestinationType: 'Dedicated'
    logs: [for category in ['ContainerAppConsoleLogs', 'ContainerAppSystemLogs']: {
      category: category
      enabled: true
    }]
  }
}

// The worker creates and removes a scratch container, which needs account scope.
resource blobAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: storage
  name: guid(storage.id, identity.id, blobContributor)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: blobContributor
  }
}

resource queueAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: jobsQueue
  name: guid(jobsQueue.id, identity.id, queueContributor)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: queueContributor
  }
}

resource tableAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: jobsTable
  name: guid(jobsTable.id, identity.id, tableContributor)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: tableContributor
  }
}

// FileREST RBAC uses /fileshares/ rather than the management plane's /shares/.
// This synthetic scope has no Bicep resource schema and is never deployed or read.
#disable-next-line BCP081
resource fileShareDataScope 'Microsoft.Storage/storageAccounts/fileServices/fileshares@2025-01-01' existing = {
  parent: fileService
  name: fileShareName
}

resource fileAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: fileShareDataScope
  name: guid(fileShareDataScope.id, identity.id, filesContributor)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: filesContributor
  }
  dependsOn: [reportShare]
}

resource registryAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, identity.id, acrPull)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: acrPull
  }
}

resource viewerAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(viewerPrincipalId)) {
  scope: storage
  name: guid(storage.id, viewerPrincipalId, monitoringReader)
  properties: {
    principalId: viewerPrincipalId
    principalType: 'Group'
    roleDefinitionId: monitoringReader
  }
}

output storageAccountName string = storage.name
output storageAccountId string = storage.id
output blobEndpoint string = storage.properties.primaryEndpoints!.blob!
output fileEndpoint string = storage.properties.primaryEndpoints!.file!
output queueEndpoint string = storage.properties.primaryEndpoints!.queue!
output tableEndpoint string = storage.properties.primaryEndpoints!.table!
output registryName string = registry.name
output registryLoginServer string = registry.properties.loginServer
output identityId string = identity.id
output identityClientId string = identity.properties.clientId
output environmentId string = deployContainerApps ? acaEnvironment.id : ''
output applicationInsightsName string = appInsights.name
output workspaceName string = workspace.name
output workspaceId string = workspace.id

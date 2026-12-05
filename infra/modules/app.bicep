// Resources inside the resource group: identity, logs, Container Apps environment, the app,
// and (AUTH_MODE=entra) a small storage account that keeps OAuth sessions across restarts.
param location string
param namePrefix string
param image string
param authMode string
@secure()
param apiKey string
param entraTenantId string
param entraClientId string
@secure()
param entraClientSecret string
@secure()
param jwtSigningKey string
param allowedUsers string
param subscriptionIds string
param allowWriteActions bool
param logAnalyticsWorkspaceId string
param sqlTargets string
@secure()
param sqlPassword string
param minReplicas int
param maxReplicas int

var suffix = uniqueString(resourceGroup().id, namePrefix)
var appName = toLower('${namePrefix}-mcp')
var isEntra = authMode == 'entra'
var storageName = toLower(take('${replace(namePrefix, '-', '')}st${suffix}', 24))
var tableContributorRoleId = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3' // Storage Table Data Contributor

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-mcp-identity'
  location: location
}

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${namePrefix}-logs-${suffix}'
  location: location
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

resource env 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${namePrefix}-env'
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
  }
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = if (isEntra) {
  name: storageName
  location: location
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    supportsHttpsTrafficOnly: true
  }
}

resource tableRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (isEntra) {
  name: guid(resourceGroup().id, storageName, identity.id, tableContributorRoleId)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableContributorRoleId)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

var hasSqlPassword = !empty(sqlPassword)
var hasJwtKey = !empty(jwtSigningKey)
var secrets = concat(
  isEntra ? [] : [ { name: 'mcp-api-key', value: apiKey } ],
  isEntra ? [ { name: 'entra-client-secret', value: entraClientSecret } ] : [],
  isEntra && hasJwtKey ? [ { name: 'jwt-signing-key', value: jwtSigningKey } ] : [],
  hasSqlPassword ? [ { name: 'sql-password', value: sqlPassword } ] : []
)

var baseEnv = [
  { name: 'AUTH_MODE', value: authMode }
  { name: 'AZURE_CLIENT_ID', value: identity.properties.clientId }
  { name: 'AZURE_SUBSCRIPTION_IDS', value: subscriptionIds }
  { name: 'ALLOW_WRITE_ACTIONS', value: string(allowWriteActions) }
  { name: 'LOG_ANALYTICS_WORKSPACE_ID', value: logAnalyticsWorkspaceId }
  { name: 'SQL_TARGETS', value: sqlTargets }
]
var jwtEnv = [ { name: 'JWT_SIGNING_KEY', secretRef: 'jwt-signing-key' } ]
var sqlEnv = hasSqlPassword ? [ { name: 'SQL_PASSWORD', secretRef: 'sql-password' } ] : []
var apikeyEnv = [ { name: 'MCP_API_KEY', secretRef: 'mcp-api-key' } ]
var entraEnv = [
  { name: 'ENTRA_TENANT_ID', value: entraTenantId }
  { name: 'ENTRA_CLIENT_ID', value: entraClientId }
  { name: 'ENTRA_CLIENT_SECRET', secretRef: 'entra-client-secret' }
  { name: 'ALLOWED_USERS', value: allowedUsers }
  { name: 'OAUTH_STATE_STORAGE_ACCOUNT', value: storageName }
]

resource app 'Microsoft.App/containerApps@2024-03-01' = {
  name: appName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  dependsOn: [ tableRole ]
  properties: {
    environmentId: env.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 8000
        transport: 'auto'
        allowInsecure: false
      }
      secrets: secrets
    }
    template: {
      containers: [
        {
          name: 'mcp'
          image: image
          resources: {
            cpu: json('0.25')
            memory: '0.5Gi'
          }
          env: concat(baseEnv, isEntra ? entraEnv : apikeyEnv, isEntra && hasJwtKey ? jwtEnv : [], sqlEnv)
          probes: [
            {
              type: 'Liveness'
              httpGet: { path: '/healthz', port: 8000 }
              initialDelaySeconds: 5
              periodSeconds: 30
            }
            {
              type: 'Readiness'
              httpGet: { path: '/healthz', port: 8000 }
              initialDelaySeconds: 2
              periodSeconds: 10
            }
          ]
        }
      ]
      scale: {
        minReplicas: minReplicas
        maxReplicas: maxReplicas
        rules: [
          {
            name: 'http'
            http: { metadata: { concurrentRequests: '20' } }
          }
        ]
      }
    }
  }
}

output containerAppName string = app.name
output mcpUrl string = 'https://${app.properties.configuration.ingress.fqdn}/mcp'
output entraRedirectUri string = 'https://${app.properties.configuration.ingress.fqdn}/auth/callback'
output principalId string = identity.properties.principalId
output clientId string = identity.properties.clientId

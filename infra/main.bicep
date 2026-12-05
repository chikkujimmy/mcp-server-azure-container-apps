// Azure MCP server on Azure Container Apps.
// Subscription-scoped so it can create the resource group AND give the managed identity Reader on the subscription.
targetScope = 'subscription'

@description('Resource group to create (or reuse) for the MCP server.')
param resourceGroupName string = 'rg-azure-mcp'

@description('Azure region for all resources.')
param location string = deployment().location

@description('Short prefix for resource names (letters and digits).')
@minLength(3)
@maxLength(12)
param namePrefix string = 'azmcp'

@description('Container image. The public prebuilt image needs no registry credentials.')
param image string = 'ghcr.io/chikkujimmy/mcp-server-azure-container-apps:latest'

@description('apikey = bearer token (quickest to start). entra = Microsoft Entra ID sign-in (recommended; needs the app registration from docs/entra-app.md).')
@allowed([
  'apikey'
  'entra'
])
param authMode string = 'apikey'

@description('API key for AUTH_MODE=apikey (32+ characters). Leave the default to generate one; read it later under Container App > Settings > Secrets > mcp-api-key.')
@secure()
param apiKey string = '${newGuid()}${newGuid()}'

@description('Entra tenant ID (AUTH_MODE=entra). Defaults to the tenant you are deploying in.')
param entraTenantId string = tenant().tenantId

@description('Application (client) ID of the Entra app registration (AUTH_MODE=entra).')
param entraClientId string = ''

@description('Client secret of the Entra app registration (AUTH_MODE=entra).')
@secure()
param entraClientSecret string = ''

@description('Optional (AUTH_MODE=entra): key that signs the tokens the server issues to MCP clients, 32+ characters. Empty = derived from the Entra client secret (rotating that secret then signs users out).')
@secure()
param jwtSigningKey string = ''

@description('Comma-separated user names / emails / object IDs allowed to use the server (AUTH_MODE=entra). Empty = anyone your Entra app lets sign in.')
param allowedUsers string = ''

@description('Comma-separated subscription IDs the server may touch. Empty = every subscription the managed identity can see.')
param subscriptionIds string = ''

@description('Give the managed identity the Reader role on THIS subscription (needs Owner or User Access Administrator). Set false to assign roles yourself.')
param assignReaderOnSubscription bool = true

@description('Register write tools (start/stop/restart, scale, tags...). They still need confirm=true and an RBAC role that allows the action.')
param allowWriteActions bool = false

@description('Optional Log Analytics workspace ID (GUID) to enable the log_analytics_query tool.')
param logAnalyticsWorkspaceId string = ''

@description('Optional: SQL targets for the Microsoft SQL troubleshooting tools (docs/sql.md). Simple format: name=server.database.windows.net/Database;other=host:3342/db  -  or a JSON list. Empty = SQL tools off.')
param sqlTargets string = ''

@description('Optional: password for SQL-authentication targets (SQL Server on a VM). Stored as a Container Apps secret and exposed as SQL_PASSWORD. Not needed for Entra / managed identity targets.')
@secure()
param sqlPassword string = ''

@description('0 = scale to zero when idle (cheapest, ~10-20 s cold start). 1 = always warm.')
@minValue(0)
@maxValue(1)
param minReplicas int = 0

@minValue(1)
@maxValue(5)
param maxReplicas int = 1

var readerRoleId = 'acdd72a7-3385-48ef-bd42-f606fba81ae7'

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: resourceGroupName
  location: location
}

module app 'modules/app.bicep' = {
  name: 'azure-mcp-app'
  scope: rg
  params: {
    location: location
    namePrefix: namePrefix
    image: image
    authMode: authMode
    apiKey: apiKey
    entraTenantId: entraTenantId
    entraClientId: entraClientId
    entraClientSecret: entraClientSecret
    jwtSigningKey: jwtSigningKey
    allowedUsers: allowedUsers
    subscriptionIds: subscriptionIds
    allowWriteActions: allowWriteActions
    logAnalyticsWorkspaceId: logAnalyticsWorkspaceId
    sqlTargets: sqlTargets
    sqlPassword: sqlPassword
    minReplicas: minReplicas
    maxReplicas: maxReplicas
  }
}

resource reader 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (assignReaderOnSubscription) {
  name: guid(subscription().id, resourceGroupName, namePrefix, readerRoleId)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', readerRoleId)
    principalId: app.outputs.principalId
    principalType: 'ServicePrincipal'
  }
}

output resourceGroup string = rg.name
output containerAppName string = app.outputs.containerAppName
output mcpUrl string = app.outputs.mcpUrl
output entraRedirectUri string = app.outputs.entraRedirectUri
output managedIdentityPrincipalId string = app.outputs.principalId
output managedIdentityClientId string = app.outputs.clientId

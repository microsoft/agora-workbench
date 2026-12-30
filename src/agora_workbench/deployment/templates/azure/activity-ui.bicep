// ---------------------------------------------------------------------------
// Deploy the Activity UI monitoring sidecar as an Azure Container App.
//
// This is a lightweight FastAPI app that receives events from MCP servers and
// streams them to browsers via SSE. It differs from MCP servers (main.bicep):
//   - No conda/volumes/heavy compute
//   - Single replica (in-memory event buffer)
//   - App-layer Entra validation (browser MSAL + service-to-service Bearer)
//   - MCP servers authenticate via managed identity token acquisition
//
// Prerequisites (same as main.bicep — created once via setup.sh):
//   - Resource group, ACR, ACA Managed Environment, Managed Identity
//   - Entra ID app registration for the activity UI (SPA redirect + Activity.Read scope)
//   - MCP servers' managed identity assigned the ActivityEventWriter app role
//
// Usage:
//   az deployment group create \
//     --resource-group <rg> \
//     --template-file  activity-ui.bicep \
//     --parameters     parameters/activity-ui.bicepparam
// ---------------------------------------------------------------------------

targetScope = 'resourceGroup'

// ── Existing infrastructure references ──────────────────────────────────────

@description('Azure region for the Container App.')
param location string = resourceGroup().location

@description('Resource ID of the existing ACA managed environment.')
param environmentId string = ''

@description('Resource ID of the existing user-assigned managed identity.')
param identityId string = ''

@description('Client ID of the existing user-assigned managed identity.')
param identityClientId string = ''

@description('ACR login server (e.g. "myacr.azurecr.io").')
param registryServer string = ''

// ── Auth ────────────────────────────────────────────────────────────────────

@description('Entra ID application client ID for browser MSAL sign-in and API token validation.')
param entraClientId string = ''

@description('Entra ID tenant ID.')
param entraTenantId string = ''

@description('Additional audience URI for service-to-service token validation (e.g. api://agora-activity-ui.<rg>).')
param entraAudience string = ''

// ── Container parameters ────────────────────────────────────────────────────

@description('Full container image reference including tag.')
param containerImage string = ''

@description('Internal port the activity UI listens on.')
param containerPort int = 8030

@description('CPU cores to allocate.')
param cpu string = '0.25'

@description('Memory in Gi to allocate.')
param memory string = '0.5Gi'

// ── Variables ───────────────────────────────────────────────────────────────

var appName = 'activity-ui'

var appEnv = [
  { name: 'ACTIVITY_UI_HOST', value: '0.0.0.0' }
  { name: 'ACTIVITY_UI_PORT', value: string(containerPort) }
  { name: 'AZURE_CLIENT_ID', value: identityClientId }
  { name: 'ENTRA_TENANT_ID', value: entraTenantId }
  { name: 'ACTIVITY_UI_CLIENT_ID', value: entraClientId }
  { name: 'ACTIVITY_UI_AUDIENCE', value: entraAudience }
]

// ── Container App ───────────────────────────────────────────────────────────

resource app 'Microsoft.App/containerApps@2024-03-01' = {
  name: appName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identityId}': {}
    }
  }
  properties: {
    managedEnvironmentId: environmentId
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: containerPort
        transport: 'http'
        allowInsecure: false
      }
      registries: [
        {
          server: registryServer
          identity: identityId
        }
      ]
    }
    template: {
      containers: [
        {
          name: appName
          image: containerImage
          resources: {
            cpu: json(cpu)
            memory: memory
          }
          env: appEnv
          probes: [
            {
              type: 'Liveness'
              httpGet: {
                path: '/health'
                port: containerPort
                scheme: 'HTTP'
              }
              initialDelaySeconds: 5
              periodSeconds: 30
              timeoutSeconds: 5
              failureThreshold: 3
            }
            {
              type: 'Readiness'
              httpGet: {
                path: '/health'
                port: containerPort
                scheme: 'HTTP'
              }
              initialDelaySeconds: 2
              periodSeconds: 10
              timeoutSeconds: 5
              failureThreshold: 3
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

// Authentication is enforced by the application, including on direct requests.
// Explicitly disable EasyAuth when upgrading an existing deployment so it does
// not intercept the browser's authorization-code/PKCE flow or SSE connections.

resource authConfig 'Microsoft.App/containerApps/authConfigs@2024-03-01' = {
  parent: app
  name: 'current'
  properties: {
    platform: {
      enabled: false
    }
  }
}

// ── Outputs ─────────────────────────────────────────────────────────────────

@description('FQDN of the deployed Activity UI.')
output fqdn string = app.properties.configuration.ingress.fqdn

@description('Full URL for ACTIVITY_UI_URL (set this in MCP server env vars).')
output activityUiUrl string = 'https://${app.properties.configuration.ingress.fqdn}'

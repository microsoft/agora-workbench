#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Set up Entra ID app registrations for MCP server and Activity UI deployment.
#
# Creates (idempotently):
#   - MCP Servers app registration (token audience for client validation)
#   - Activity UI app registration (browser SPA + service-to-service audience)
#   - Delegated Activity.Read scope for authenticated browser readers
#   - App role on Activity UI for managed identity (service-to-service auth)
#   - App role assignment granting the managed identity access to the Activity UI
#
# No secrets are created or required — the entire auth chain is credential-based
# using managed identity and browser authorization-code/PKCE sign-in.
#
# After running, copy the printed values into deployment/.env.server.
#
# Prerequisites:
#   - az cli authenticated (`az login`) with permissions to create app registrations
#   - A pre-existing user-assigned managed identity
#
# Usage:
#   ./setup-app-registrations.sh \
#     --tenant-id 72f988bf-86f1-41af-91ab-2d7cd011db47 \
#     --resource-group agora-mcp-rg \
#     --identity-id /subscriptions/<SUB>/resourceGroups/<RG>/providers/Microsoft.ManagedIdentity/userAssignedIdentities/<NAME>
#
#   # With Activity UI FQDN (if already deployed):
#   ./setup-app-registrations.sh \
#     --tenant-id <TENANT> \
#     --resource-group <RG> \
#     --identity-id <ID> \
#     --activity-ui-fqdn activity-ui.happyocean.eastus.azurecontainerapps.io
# ---------------------------------------------------------------------------

set -euo pipefail

# ── Defaults ─────────────────────────────────────────────────────────────────

TENANT_ID=""
IDENTITY_ID=""
RESOURCE_GROUP=""
SERVICE_MGMT_REF=""
MCP_APP_NAME=""
ACTIVITY_UI_APP_NAME=""
ACTIVITY_UI_FQDN=""

# ── Usage ────────────────────────────────────────────────────────────────────

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Required:
  --tenant-id, -t       ID      Entra ID (Azure AD) tenant ID
  --identity-id         ID      Full resource ID of the MCP servers' managed identity
  --resource-group, -g  NAME    Resource group name (scopes app identifier URIs for uniqueness)

Optional:
  --service-management-reference ID  Service Tree ID (required on Microsoft tenant)
  --mcp-app-name        NAME    Display name for MCP app registration (default: "Agora MCP Servers")
  --activity-ui-name    NAME    Display name for Activity UI app registration (default: "Agora Activity UI")
  --activity-ui-fqdn    FQDN    Activity UI hostname (sets SPA redirect URI for browser sign-in)
  -h, --help                    Show this help message
EOF
    exit 0
}

# ── Parse arguments ──────────────────────────────────────────────────────────

while [[ $# -gt 0 ]]; do
    case $1 in
        --tenant-id|-t)       TENANT_ID="$2";          shift 2 ;;
        --identity-id)        IDENTITY_ID="$2";        shift 2 ;;
        --resource-group|-g)  RESOURCE_GROUP="$2";     shift 2 ;;
        --service-management-reference) SERVICE_MGMT_REF="$2"; shift 2 ;;
        --mcp-app-name)       MCP_APP_NAME="$2";       shift 2 ;;
        --activity-ui-name)   ACTIVITY_UI_APP_NAME="$2"; shift 2 ;;
        --activity-ui-fqdn)   ACTIVITY_UI_FQDN="$2";   shift 2 ;;
        -h|--help)            usage ;;
        *)                    echo "Unknown option: $1" >&2; exit 1 ;;
    esac
done

# ── Validate ─────────────────────────────────────────────────────────────────

if [[ -z "$TENANT_ID" ]]; then
    echo "ERROR: --tenant-id is required." >&2; exit 1
fi
if [[ -z "$IDENTITY_ID" ]]; then
    echo "ERROR: --identity-id is required." >&2; exit 1
fi
if [[ -z "$RESOURCE_GROUP" ]]; then
    echo "ERROR: --resource-group is required." >&2; exit 1
fi

# Default display names (clean, human-friendly).
if [[ -z "$MCP_APP_NAME" ]]; then
    MCP_APP_NAME="Agora MCP Servers"
fi
if [[ -z "$ACTIVITY_UI_APP_NAME" ]]; then
    ACTIVITY_UI_APP_NAME="Agora Activity UI"
fi

# Identifier URIs are scoped by resource group for uniqueness within the tenant.
# These serve as the canonical lookup key (display names are not unique in Entra).
MCP_IDENTIFIER_URI="api://agora-mcp-servers.${RESOURCE_GROUP}"
UI_IDENTIFIER_URI="api://agora-activity-ui.${RESOURCE_GROUP}"

# ── Helpers ──────────────────────────────────────────────────────────────────

# Find an app registration by its identifier URI. Returns appId or empty string.
find_app_by_uri() {
    local uri="$1"
    az ad app show --id "$uri" --query appId -o tsv 2>/dev/null || true
}

# Generate a stable GUID from a seed string (deterministic, avoids drift on re-runs).
generate_uuid() {
    python3 -c "import uuid, sys; print(uuid.uuid5(uuid.NAMESPACE_DNS, sys.argv[1]))" "$1"
}

echo "=== Entra ID App Registration Setup ==="
echo "  Tenant:         $TENANT_ID"
echo "  Resource group: $RESOURCE_GROUP"
echo "  MCP app:        $MCP_APP_NAME  ($MCP_IDENTIFIER_URI)"
echo "  Activity UI:    $ACTIVITY_UI_APP_NAME  ($UI_IDENTIFIER_URI)"
echo ""

# ── 1. Resolve managed identity ─────────────────────────────────────────────

echo ">> Resolving managed identity..."
MI_CLIENT_ID=$(az identity show --ids "$IDENTITY_ID" --query clientId -o tsv)
MI_OBJECT_ID=$(az ad sp show --id "$MI_CLIENT_ID" --query id -o tsv 2>/dev/null || true)

if [[ -z "$MI_OBJECT_ID" ]]; then
    echo "   Creating service principal for managed identity..."
    MI_OBJECT_ID=$(az ad sp create --id "$MI_CLIENT_ID" --query id -o tsv)
fi
echo "   Client ID:  $MI_CLIENT_ID"
echo "   Object ID:  $MI_OBJECT_ID"
echo ""

# ── 2. MCP Servers app registration ─────────────────────────────────────────

echo ">> Setting up MCP Servers app registration..."
MCP_APP_ID=$(find_app_by_uri "$MCP_IDENTIFIER_URI")

if [[ -n "$MCP_APP_ID" ]]; then
    echo "   Found existing: $MCP_APP_ID"
else
    echo "   Creating app registration '$MCP_APP_NAME'..."
    MCP_APP_ID=$(az ad app create \
        --display-name "$MCP_APP_NAME" \
        --sign-in-audience AzureADMyOrg \
        ${SERVICE_MGMT_REF:+--service-management-reference "$SERVICE_MGMT_REF"} \
        --query appId -o tsv)
    echo "   Created: $MCP_APP_ID"

    # Ensure service principal exists
    az ad sp create --id "$MCP_APP_ID" --output none 2>/dev/null || true
fi

# Set Application ID URI (keep api://<appId> for EasyAuth + scoped URI for lookup)
echo "   Setting identifier URI ($MCP_IDENTIFIER_URI)..."
az ad app update --id "$MCP_APP_ID" \
    --identifier-uris "api://$MCP_APP_ID" "$MCP_IDENTIFIER_URI" \
    --output none
echo "   Done."
echo ""

# ── 3. Activity UI app registration ─────────────────────────────────────────

echo ">> Setting up Activity UI app registration..."
UI_APP_ID=$(find_app_by_uri "$UI_IDENTIFIER_URI")

if [[ -n "$UI_APP_ID" ]]; then
    echo "   Found existing: $UI_APP_ID"
else
    echo "   Creating app registration '$ACTIVITY_UI_APP_NAME'..."
    UI_APP_ID=$(az ad app create \
        --display-name "$ACTIVITY_UI_APP_NAME" \
        --sign-in-audience AzureADMyOrg \
        ${SERVICE_MGMT_REF:+--service-management-reference "$SERVICE_MGMT_REF"} \
        --query appId -o tsv)
    echo "   Created: $UI_APP_ID"

    # Ensure service principal exists
    az ad sp create --id "$UI_APP_ID" --output none 2>/dev/null || true
fi

# Set Application ID URI (resource-group-scoped for tenant uniqueness)
echo "   Setting identifier URI ($UI_IDENTIFIER_URI)..."
az ad app update --id "$UI_APP_ID" \
    --identifier-uris "api://$UI_APP_ID" "$UI_IDENTIFIER_URI" \
    --output none

# Preserve existing API scopes and SPA redirects when configuring browser auth.
UI_OBJECT_ID=$(az ad app show --id "$UI_APP_ID" --query id -o tsv)
UI_BROWSER_CONFIG=$(az rest --method GET \
    --uri "https://graph.microsoft.com/v1.0/applications/${UI_OBJECT_ID}?\$select=api,spa")
READER_SCOPE_ID=$(generate_uuid "Activity.Read-${UI_APP_ID}")
REDIRECT_URI="https://${ACTIVITY_UI_FQDN:-localhost}/auth/redirect"
UI_BROWSER_PATCH=$(python3 -c '
import json, sys
config = json.loads(sys.argv[1])
api = config.get("api") or {}
scopes = api.get("oauth2PermissionScopes") or []
if not any(scope.get("value") == "Activity.Read" for scope in scopes):
    scopes.append({
        "id": sys.argv[2], "value": "Activity.Read", "type": "User", "isEnabled": True,
        "adminConsentDisplayName": "Read Activity UI events",
        "adminConsentDescription": "Read all events in the shared Activity UI feed.",
        "userConsentDisplayName": "Read Activity UI events",
        "userConsentDescription": "Read all events in the shared Activity UI feed.",
    })
api["oauth2PermissionScopes"] = scopes
api["requestedAccessTokenVersion"] = 2
spa = config.get("spa") or {}
redirects = spa.get("redirectUris") or []
if sys.argv[3] not in redirects:
    redirects.append(sys.argv[3])
spa["redirectUris"] = redirects
print(json.dumps({"api": api, "spa": spa}))
' "$UI_BROWSER_CONFIG" "$READER_SCOPE_ID" "$REDIRECT_URI")
az rest --method PATCH \
    --uri "https://graph.microsoft.com/v1.0/applications/${UI_OBJECT_ID}" \
    --headers "Content-Type=application/json" \
    --body "$UI_BROWSER_PATCH" --output none

echo "   Done."
echo ""

# ── 4. Define app role on Activity UI for service-to-service access ──────────

echo ">> Configuring app role on Activity UI..."
APP_ROLE_ID=$(generate_uuid "ActivityEventWriter-${UI_APP_ID}")

# Read current app roles and check if ours exists
EXISTING_ROLE=$(az ad app show --id "$UI_APP_ID" \
    --query "appRoles[?value=='ActivityEventWriter'].id" -o tsv)

if [[ -n "$EXISTING_ROLE" ]]; then
    echo "   App role 'ActivityEventWriter' already exists."
    APP_ROLE_ID="$EXISTING_ROLE"
else
    echo "   Adding app role 'ActivityEventWriter'..."
    # Merge with existing app roles to avoid overwriting them
    UI_OBJECT_ID=$(az ad app show --id "$UI_APP_ID" --query id -o tsv)
    EXISTING_ROLES=$(az rest --method GET \
        --uri "https://graph.microsoft.com/v1.0/applications/${UI_OBJECT_ID}" \
        --query "appRoles" 2>/dev/null || echo "[]")
    NEW_ROLE="{\"id\": \"$APP_ROLE_ID\", \"allowedMemberTypes\": [\"Application\"], \"displayName\": \"Activity Event Writer\", \"description\": \"Allows MCP servers to publish events to the Activity UI\", \"value\": \"ActivityEventWriter\", \"isEnabled\": true}"
    MERGED_ROLES=$(python3 -c "
import json, sys
existing = json.loads(sys.argv[1]) if sys.argv[1] != '[]' else []
existing.append(json.loads(sys.argv[2]))
print(json.dumps({'appRoles': existing}))
" "$EXISTING_ROLES" "$NEW_ROLE")
    az rest --method PATCH \
        --uri "https://graph.microsoft.com/v1.0/applications/${UI_OBJECT_ID}" \
        --headers "Content-Type=application/json" \
        --body "$MERGED_ROLES" --output none
    echo "   Done."
fi
echo ""

# ── 5. Assign app role to managed identity ───────────────────────────────────

echo ">> Assigning app role to managed identity..."
UI_SP_ID=$(az ad sp show --id "$UI_APP_ID" --query id -o tsv)

# Check if assignment already exists
EXISTING_ASSIGNMENT=$(az rest --method GET \
    --uri "https://graph.microsoft.com/v1.0/servicePrincipals/${UI_SP_ID}/appRoleAssignedTo" \
    --query "value[?principalId=='${MI_OBJECT_ID}' && appRoleId=='${APP_ROLE_ID}'].id" -o tsv 2>/dev/null || true)

if [[ -n "$EXISTING_ASSIGNMENT" ]]; then
    echo "   Role assignment already exists."
else
    az rest --method POST \
        --uri "https://graph.microsoft.com/v1.0/servicePrincipals/${UI_SP_ID}/appRoleAssignedTo" \
        --headers "Content-Type=application/json" \
        --body "{
            \"principalId\": \"$MI_OBJECT_ID\",
            \"resourceId\": \"$UI_SP_ID\",
            \"appRoleId\": \"$APP_ROLE_ID\"
        }" --output none
    echo "   Done."
fi
echo ""

# ── Summary ──────────────────────────────────────────────────────────────────

echo "============================================================"
echo " App registration setup complete! (fully secretless)"
echo ""
echo " Add the following to deployment/.env.server:"
echo ""
echo "   # MCP Server auth (token validation)"
echo "   ENTRA_CLIENT_ID=$MCP_APP_ID"
echo "   ENTRA_TENANT_ID=$TENANT_ID"
echo ""
echo "   # Activity UI (browser sign-in + API validation)"
echo "   ACTIVITY_UI_CLIENT_ID=$UI_APP_ID"
echo ""
echo "   # Activity UI (MCP servers use this to acquire tokens for event publishing)"
echo "   ACTIVITY_UI_AUDIENCE=$UI_IDENTIFIER_URI"
echo ""
echo "============================================================"

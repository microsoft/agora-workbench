"""Exercise browser registration setup without contacting Azure."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("scope_type", "scope_enabled", "reader_role_exists"),
    [(None, True, False), ("User", True, False), ("User", False, True), ("Admin", True, True)],
)
def test_browser_registration_preserves_existing_configuration(tmp_path, scope_type, scope_enabled, reader_role_exists):
    config_path = tmp_path / "browser-config.json"
    patch_log = tmp_path / "patches.jsonl"
    other_scope = {"id": "existing-scope", "value": "Other.Read"}
    scopes = [other_scope]
    if scope_type:
        scopes.append(
            {
                "id": "existing-reader-scope",
                "value": "Activity.Read",
                "type": scope_type,
                "isEnabled": scope_enabled,
                "adminConsentDisplayName": "Read Activity UI events",
                "adminConsentDescription": "Read the shared feed.",
            }
        )
    writer_role = {
        "id": "writer-role-id",
        "value": "ActivityEventWriter",
        "allowedMemberTypes": ["Application"],
        "isEnabled": True,
    }
    other_role = {"id": "other-role-id", "value": "Other.Role", "allowedMemberTypes": ["User"], "isEnabled": True}
    roles = [writer_role, other_role]
    if reader_role_exists:
        roles.append(
            {
                "id": "existing-reader-role",
                "value": "ActivityEventReader",
                "allowedMemberTypes": ["User"],
                "isEnabled": True,
            }
        )
    config_path.write_text(
        json.dumps(
            {
                "api": {"oauth2PermissionScopes": scopes, "acceptMappedClaims": False},
                "spa": {"redirectUris": ["https://other.example/callback"]},
                "appRoles": roles,
            }
        )
    )
    az = tmp_path / "az"
    az.write_text(
        f"#!{sys.executable}\n"
        + """import json, os, sys
from pathlib import Path

args = sys.argv[1:]
config_path = Path(os.environ["TEST_BROWSER_CONFIG"])
if args[:2] == ["identity", "show"]:
    print("managed-identity-client")
elif args[:3] == ["ad", "sp", "show"]:
    print("service-principal-id")
elif args[:3] == ["ad", "app", "show"]:
    query = args[args.index("--query") + 1]
    if query == "appId":
        print("ui-client" if "activity-ui" in args[args.index("--id") + 1] else "mcp-client")
    elif query == "id":
        print("ui-object")
    elif "ActivityEventWriter" in query:
        print("writer-role-id")
    else:
        raise SystemExit(f"Unexpected query: {query}")
elif args[:3] == ["ad", "app", "update"]:
    pass
elif args[0] == "rest":
    uri = args[args.index("--uri") + 1]
    method = args[args.index("--method") + 1]
    if method == "GET" and "/applications/ui-object?$select=" in uri:
        config = json.loads(config_path.read_text())
        fields = uri.split("$select=", 1)[1].split(",")
        print(json.dumps({field: config.get(field) for field in fields}))
    elif method == "PATCH" and uri.endswith("/applications/ui-object"):
        config = json.loads(config_path.read_text())
        patch = json.loads(args[args.index("--body") + 1])
        old_scopes = {scope["id"]: scope for scope in config["api"]["oauth2PermissionScopes"]}
        for scope in patch.get("api", {}).get("oauth2PermissionScopes", []):
            old = old_scopes.get(scope["id"], {})
            if old.get("isEnabled") and old.get("type") != scope.get("type"):
                raise SystemExit("Disable a scope before changing its consent type")
        with open(os.environ["TEST_PATCH_LOG"], "a") as log:
            log.write(json.dumps(patch) + "\\n")
        config.update(patch)
        config_path.write_text(json.dumps(config))
    elif method == "GET" and uri.endswith("/appRoleAssignedTo"):
        print("existing-writer-assignment")
    else:
        raise SystemExit(f"Unexpected request: {args}")
else:
    raise SystemExit(f"Unexpected az invocation: {args}")
"""
    )
    az.chmod(0o755)
    script = Path(__file__).parents[1] / "templates" / "azure" / "setup-app-registrations.sh"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "TEST_BROWSER_CONFIG": str(config_path),
        "TEST_PATCH_LOG": str(patch_log),
    }
    command = [
        "bash",
        str(script),
        "--tenant-id",
        "test-tenant",
        "--identity-id",
        "test-identity",
        "--resource-group",
        "test-rg",
        "--activity-ui-fqdn",
        "activity.example",
    ]
    subprocess.run(command, env=env, check=True, capture_output=True, text=True)
    first_config = json.loads(config_path.read_text())
    subprocess.run(command, env=env, check=True, capture_output=True, text=True)
    config = json.loads(config_path.read_text())
    assert config == first_config
    assert config["spa"]["redirectUris"] == ["https://other.example/callback", "https://activity.example/auth/redirect"]
    assert config["api"]["requestedAccessTokenVersion"] == 2
    assert config["api"]["acceptMappedClaims"] is False
    scopes = config["api"]["oauth2PermissionScopes"]
    assert scopes[0] == other_scope
    reader_scopes = [scope for scope in scopes if scope["value"] == "Activity.Read"]
    assert len(reader_scopes) == 1
    assert reader_scopes[0]["isEnabled"] is True
    assert reader_scopes[0]["type"] == "Admin"
    if scope_type:
        assert reader_scopes[0]["id"] == "existing-reader-scope"
    assert config["appRoles"][:2] == [writer_role, other_role]
    reader_roles = [role for role in config["appRoles"] if role["value"] == "ActivityEventReader"]
    assert len(reader_roles) == 1
    assert reader_roles[0]["allowedMemberTypes"] == ["User"]
    assert reader_roles[0]["isEnabled"] is True
    if reader_role_exists:
        assert reader_roles[0]["id"] == "existing-reader-role"
    patches = [json.loads(line) for line in patch_log.read_text().splitlines()]
    disabled_scopes = [
        scope
        for patch in patches
        for scope in patch.get("api", {}).get("oauth2PermissionScopes", [])
        if scope["value"] == "Activity.Read" and not scope["isEnabled"]
    ]
    assert len(disabled_scopes) == int(scope_type == "User" and scope_enabled)

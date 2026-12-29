"""Exercise browser registration setup without contacting Azure."""

import json
import os
import subprocess
import sys
from pathlib import Path


def test_browser_registration_preserves_existing_scopes_and_redirects(tmp_path):
    config_path = tmp_path / "browser-config.json"
    config_path.write_text(
        json.dumps(
            {
                "api": {"oauth2PermissionScopes": [{"id": "existing-scope", "value": "Other.Read"}]},
                "spa": {"redirectUris": ["https://other.example/callback"]},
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
    if method == "GET" and "$select=api,spa" in uri:
        print(config_path.read_text())
    elif method == "PATCH" and uri.endswith("/applications/ui-object"):
        config_path.write_text(args[args.index("--body") + 1])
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
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "TEST_BROWSER_CONFIG": str(config_path)}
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
    for _ in range(2):
        subprocess.run(command, env=env, check=True, capture_output=True, text=True)
    config = json.loads(config_path.read_text())
    assert config["spa"]["redirectUris"] == ["https://other.example/callback", "https://activity.example/auth/redirect"]
    assert config["api"]["requestedAccessTokenVersion"] == 2
    scopes = config["api"]["oauth2PermissionScopes"]
    assert scopes[0] == {"id": "existing-scope", "value": "Other.Read"}
    reader_scopes = [scope for scope in scopes if scope["value"] == "Activity.Read"]
    assert len(reader_scopes) == 1
    assert reader_scopes[0]["isEnabled"] is True

"""Documentation publishing permissions and Git-only artifact handoff."""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml


WORKFLOW_PATH = Path(__file__).resolve().parents[4] / ".github" / "workflows" / "docs.yml"


@pytest.fixture
def workflow():
    return yaml.safe_load(WORKFLOW_PATH.read_text())


def _step(job, name):
    return next(step for step in job["steps"] if step.get("name") == name)


def test_docs_dependencies_have_only_read_access(workflow):
    build = workflow["jobs"]["build"]
    assert build.get("permissions", workflow["permissions"]) == {"contents": "read"}
    checkout = next(step for step in build["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False
    assert "--push" not in _step(build, "Build documentation branch")["run"]
    assert "github.token" not in json.dumps(build)
    assert "secrets.GITHUB_TOKEN" not in json.dumps(build)


def test_write_access_is_confined_to_git_only_publishing(workflow):
    deploy = workflow["jobs"]["deploy"]
    assert deploy["needs"] == "build"
    assert deploy["permissions"] == {"contents": "write"}
    for step in deploy["steps"]:
        if "uses" in step:
            assert step["uses"].startswith("actions/download-artifact@")
        assert "uv " not in step.get("run", "")
        assert "mike " not in step.get("run", "")
        if step.get("name") != "Push documentation branch":
            assert "github.token" not in json.dumps(step)


@pytest.mark.parametrize("advance_remote", [False, True])
def test_documentation_bundle_publishes_only_gh_pages_without_persisting_credentials(
    workflow, tmp_path, advance_remote
):
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Documentation test",
        "GIT_AUTHOR_EMAIL": "docs@example.test",
        "GIT_COMMITTER_NAME": "Documentation test",
        "GIT_COMMITTER_EMAIL": "docs@example.test",
        "GIT_TERMINAL_PROMPT": "0",
    }

    def run(*command, cwd=tmp_path, extra_env=None, check=True):
        return subprocess.run(
            command, cwd=cwd, env={**env, **(extra_env or {})}, check=check, capture_output=True, text=True
        )

    server_root = tmp_path / "server"
    remote = server_root / "test" / "docs.git"
    run("git", "init", "--bare", str(remote))
    source = tmp_path / "source"
    source.mkdir()
    run("git", "init", "-b", "main", cwd=source)
    (source / "README.md").write_text("Source branch must not change.\n")
    run("git", "add", ".", cwd=source)
    run("git", "commit", "-m", "Source", cwd=source)
    main_head = run("git", "rev-parse", "HEAD", cwd=source).stdout.strip()
    run("git", "remote", "add", "origin", str(remote), cwd=source)
    run("git", "push", "origin", "main", cwd=source)
    run("git", "switch", "-c", "gh-pages", cwd=source)
    (source / "versions.json").write_text('[{"version":"0.1.0","aliases":["latest"]}]\n')
    run("git", "add", ".", cwd=source)
    run("git", "commit", "-m", "Existing docs", cwd=source)
    run("git", "push", "origin", "gh-pages", cwd=source)
    (source / "dev").mkdir()
    (source / "dev" / "index.html").write_text("Updated development documentation.\n")
    run("git", "add", ".", cwd=source)
    run("git", "commit", "-m", "Build docs", cwd=source)
    built_head = run("git", "rev-parse", "HEAD", cwd=source).stdout.strip()

    build_temp = tmp_path / "build-temp"
    build_temp.mkdir()
    run(
        "bash",
        "-c",
        _step(workflow["jobs"]["build"], "Package documentation branch")["run"],
        cwd=source,
        extra_env={"RUNNER_TEMP": str(build_temp)},
    )
    deploy_temp = tmp_path / "deploy-temp"
    artifact_dir = deploy_temp / "documentation-branch"
    artifact_dir.mkdir(parents=True)
    shutil.copyfile(build_temp / "gh-pages.bundle", artifact_dir / "gh-pages.bundle")
    deploy = workflow["jobs"]["deploy"]
    deploy_env = {
        "RUNNER_TEMP": str(deploy_temp),
        "GITHUB_SERVER_URL": server_root.as_uri(),
        "GITHUB_REPOSITORY": "test/docs",
    }
    run("bash", "-c", _step(deploy, "Import documentation branch")["run"], extra_env=deploy_env)
    if advance_remote:
        (source / "newer.html").write_text("A concurrent documentation update.\n")
        run("git", "add", ".", cwd=source)
        run("git", "commit", "-m", "Concurrent update", cwd=source)
        run("git", "push", "origin", "gh-pages", cwd=source)
    remote_head = run("git", "--git-dir", str(remote), "rev-parse", "gh-pages").stdout.strip()

    token = "fake-docs-publishing-token"
    pushed = run(
        "bash",
        "-c",
        _step(deploy, "Push documentation branch")["run"],
        extra_env={**deploy_env, "GH_TOKEN": token},
        check=False,
    )

    assert (pushed.returncode != 0) is advance_remote
    expected_head = remote_head if advance_remote else built_head
    assert run("git", "--git-dir", str(remote), "rev-parse", "gh-pages").stdout.strip() == expected_head
    assert run("git", "--git-dir", str(remote), "rev-parse", "main").stdout.strip() == main_head
    config = (deploy_temp / "docs-publish.git" / "config").read_text()
    assert token not in config
    assert base64.b64encode(f"x-access-token:{token}".encode()).decode() not in config
    assert "extraheader" not in config.lower()

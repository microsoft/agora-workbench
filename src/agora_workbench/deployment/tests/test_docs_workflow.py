"""Regression tests for the documentation build/publish boundary.

CI requires the docs dependency group; local builds without it may skip mike tests.
"""

import importlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[4]
GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}


@pytest.fixture(scope="module")
def workflow():
    return yaml.safe_load((REPO_ROOT / ".github/workflows/docs.yml").read_text())


def _step(workflow, job, name):
    return next(step for step in workflow["jobs"][job]["steps"] if step.get("name") == name)


def _git(directory, *args):
    location = ["--git-dir", str(directory)] if (directory / "objects").is_dir() else ["-C", str(directory)]
    return subprocess.check_output(
        ["git", *location, "-c", "core.hooksPath=/dev/null", *args],
        env=os.environ | GIT_ENV,
        text=True,
        stderr=subprocess.PIPE,
        timeout=20,
    ).strip()


def _require_mike():
    if os.environ.get("CI") == "true":
        importlib.import_module("mike")
    else:
        pytest.importorskip("mike")


@pytest.mark.parametrize("ci", ["true", "false"])
def test_missing_mike_fails_in_ci_but_skips_locally(monkeypatch, ci):
    monkeypatch.setenv("CI", ci)
    monkeypatch.setitem(sys.modules, "mike", None)
    expected = ModuleNotFoundError if ci == "true" else pytest.skip.Exception
    with pytest.raises(expected):
        _require_mike()


@pytest.mark.parametrize(
    ("event_name", "changed_path", "run_tests"),
    [
        ("pull_request", ".github/workflows/docs.yml", True),
        ("pull_request", ".github/workflows/tests.yaml", True),
        ("pull_request", "src/example.py", True),
        ("pull_request", "docs/guide.md", False),
        ("pull_request", ".github/workflows/docs.yml.bak", False),
        ("workflow_dispatch", "docs/guide.md", True),
    ],
)
def test_ci_change_detection_runs_docs_workflow_regressions(tmp_path, event_name, changed_path, run_tests):
    source = tmp_path / "source"
    source.mkdir()
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "--template=", str(remote))
    _git(source, "init", "--initial-branch=main", "--template=")
    _git(source, "config", "user.name", "Documentation test")
    _git(source, "config", "user.email", "docs@example.com")
    _git(source, "remote", "add", "origin", str(remote))
    changed = source / changed_path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text("before\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "Base")
    _git(source, "push", "origin", "main")
    _git(source, "switch", "-c", "topic")
    changed.write_text("after\n")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "Change one file")

    tests_workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/tests.yaml").read_text())
    script = _step(tests_workflow, "changes", "Detect changes")["run"]
    script = script.replace("${{ github.event_name }}", event_name).replace("${{ github.base_ref }}", "main")
    output = tmp_path / "outputs"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=source,
        env=os.environ | GIT_ENV | {"GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_text().strip() == f"tests={str(run_tests).lower()}"


def test_ref_controlled_build_has_no_publishing_authority(workflow):
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {}
    assert jobs["build"]["permissions"] == {"contents": "read"}
    assert "github.token" not in json.dumps(jobs["build"])
    assert "secrets.GITHUB_TOKEN" not in json.dumps(jobs["build"])
    assert [name for name, job in jobs.items() if job.get("permissions", {}).get("contents") == "write"] == ["deploy"]
    assert jobs["deploy"]["needs"] == "build"
    assert jobs["build"]["outputs"]["artifact_name"] == "${{ steps.deployment.outputs.artifact_name }}"
    assert _step(workflow, "build", "Upload documentation deployment")["with"]["name"] == (
        "${{ steps.deployment.outputs.artifact_name }}"
    )
    assert _step(workflow, "deploy", "Download documentation deployment")["with"]["name"] == (
        "${{ needs.build.outputs.artifact_name }}"
    )

    steps = jobs["build"]["steps"]
    validation = _step(workflow, "build", "Validate documentation deployment")
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False
    assert checkout["with"]["ref"] == "${{ steps.validation.outputs.source_ref }}"
    assert (
        steps.index(validation)
        < steps.index(checkout)
        < steps.index(_step(workflow, "build", "Install docs dependencies"))
    )
    assert "--push" not in _step(workflow, "build", "Build versioned documentation")["run"]

    publisher_steps = jobs["deploy"]["steps"]
    assert len(publisher_steps) == 2
    assert publisher_steps[0]["uses"].startswith("actions/download-artifact@")
    assert publisher_steps[1]["name"] == "Publish documentation"
    assert "uv " not in publisher_steps[1]["run"]
    assert "mike " not in publisher_steps[1]["run"]
    assert not any(step.get("uses", "").startswith("actions/checkout@") for step in publisher_steps)


@pytest.mark.parametrize(
    ("source_ref", "version", "aliases", "latest", "expected_ref", "expected_version"),
    [
        ("refs/heads/main", "", "", False, "refs/heads/main", "dev"),
        ("v0.4.5", "0.4.5", "0.4 latest", True, "refs/tags/v0.4.5", "0.4.5"),
        ("refs/tags/v0.3.0", "0.3.0", "0.3", False, "refs/tags/v0.3.0", "0.3.0"),
        ("v0.2.0", "0.2.0", "", False, "refs/tags/v0.2.0", "0.2.0"),
    ],
)
def test_deployment_validation_preserves_dev_and_release_inputs(
    workflow, tmp_path, source_ref, version, aliases, latest, expected_ref, expected_version
):
    output = tmp_path / "outputs"
    result = subprocess.run(
        ["bash", "-c", _step(workflow, "build", "Validate documentation deployment")["run"]],
        env=os.environ
        | {
            "SOURCE_REF": source_ref,
            "DOCS_VERSION": version,
            "DOCS_ALIASES": aliases,
            "SET_LATEST_DEFAULT": str(latest).lower(),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert dict(line.split("=", 1) for line in output.read_text().splitlines()) == {
        "source_ref": expected_ref,
        "version": expected_version,
        "aliases": aliases,
        "set_latest_default": str(latest).lower(),
    }


@pytest.mark.parametrize(
    ("source_ref", "version", "aliases", "latest"),
    [
        ("refs/heads/topic", "", "", False),
        ("refs/heads/v0.4.5", "0.4.5", "", False),
        ("v0.4.4", "0.4.5", "", False),
        ("v0.4.5", "--invalid", "", False),
        ("v0.4.5", "0.4.5", "--invalid", False),
        ("v0.4.5", "0.4.5", "0.4", True),
    ],
)
def test_deployment_validation_rejects_bad_inputs_before_checkout(
    workflow, tmp_path, source_ref, version, aliases, latest
):
    output = tmp_path / "outputs"
    result = subprocess.run(
        ["bash", "-c", _step(workflow, "build", "Validate documentation deployment")["run"]],
        env=os.environ
        | {
            "SOURCE_REF": source_ref,
            "DOCS_VERSION": version,
            "DOCS_ALIASES": aliases,
            "SET_LATEST_DEFAULT": str(latest).lower(),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert not output.exists()


@pytest.fixture
def pages_repository(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "--template=", str(remote))
    _git(source, "init", "--initial-branch=main", "--template=")
    _git(source, "config", "user.name", "Documentation test")
    _git(source, "config", "user.email", "docs@example.com")
    _git(source, "remote", "add", "origin", str(remote))
    (source / "README").write_text("source branch")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "Source")
    main_sha = _git(source, "rev-parse", "HEAD")
    _git(source, "push", "origin", "main")
    _git(source, "switch", "--orphan", "gh-pages")
    (source / "0.1.0").mkdir()
    (source / "0.1.0/index.html").write_text("previous documentation")
    (source / "versions.json").write_text(json.dumps([{"version": "0.1.0", "title": "0.1.0", "aliases": []}]))
    _git(source, "add", ".")
    _git(source, "commit", "-m", "Existing documentation")
    _git(source, "push", "origin", "gh-pages")
    return source, remote, main_sha


@pytest.mark.parametrize("concurrent_update", [False, True])
def test_publisher_treats_bundle_as_data_and_only_fast_forwards_pages(
    workflow, tmp_path, pages_repository, concurrent_update
):
    source, remote, main_sha = pages_repository
    previous_pages = _git(source, "rev-parse", "gh-pages")
    sentinel = tmp_path / "executed"
    payload = source / "payload.sh"
    payload.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(sentinel))}\n")
    payload.chmod(0o755)
    _git(source, "add", ".")
    _git(source, "commit", "-m", "Generated documentation")
    built_pages = _git(source, "rev-parse", "HEAD")
    _git(source, "branch", "-f", "main", "HEAD")

    runner_temp = tmp_path / "runner"
    artifact = runner_temp / "docs-deployment"
    artifact.mkdir(parents=True)
    _git(source, "bundle", "create", str(artifact / "docs-site.bundle"), "--all")
    if concurrent_update:
        _git(source, "switch", "-c", "concurrent", previous_pages)
        (source / "concurrent.html").write_text("newer remote documentation")
        _git(source, "add", ".")
        _git(source, "commit", "-m", "Concurrent documentation update")
        _git(source, "push", "origin", "HEAD:refs/heads/gh-pages")
    remote_before_publish = _git(remote, "rev-parse", "refs/heads/gh-pages")

    result = subprocess.run(
        ["bash", "-c", _step(workflow, "deploy", "Publish documentation")["run"]],
        env=os.environ
        | GIT_ENV
        | {"RUNNER_TEMP": str(runner_temp), "REPOSITORY_URL": str(remote), "GH_TOKEN": "unused-for-local-remote"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    if concurrent_update:
        assert result.returncode != 0
        assert _git(remote, "rev-parse", "refs/heads/gh-pages") == remote_before_publish
    else:
        assert result.returncode == 0, result.stderr
        assert _git(remote, "rev-parse", "refs/heads/gh-pages") == built_pages
        assert _git(remote, "show", "refs/heads/gh-pages:0.1.0/index.html") == "previous documentation"
    assert _git(remote, "rev-parse", "refs/heads/main") == main_sha
    assert not sentinel.exists()
    assert _git(runner_temp / "docs-publish.git", "rev-parse", "--is-bare-repository") == "true"
    publisher_config = (runner_temp / "docs-publish.git" / "config").read_text()
    assert "unused-for-local-remote" not in publisher_config
    assert "extraheader" not in publisher_config.lower()
    assert "credential" not in publisher_config.lower()


@pytest.mark.parametrize("artifact_kind", ["directory", "symlink", "invalid-bundle"])
def test_publisher_rejects_non_bundle_artifacts(workflow, tmp_path, pages_repository, artifact_kind):
    source, remote, _main_sha = pages_repository
    previous_pages = _git(remote, "rev-parse", "refs/heads/gh-pages")
    runner_temp = tmp_path / "runner"
    artifact = runner_temp / "docs-deployment"
    artifact.mkdir(parents=True)
    bundle = artifact / "docs-site.bundle"
    if artifact_kind == "directory":
        bundle.mkdir()
    elif artifact_kind == "symlink":
        target = tmp_path / "other.bundle"
        _git(source, "bundle", "create", str(target), "refs/heads/gh-pages")
        bundle.symlink_to(target)
    else:
        bundle.write_text("not a Git bundle")

    result = subprocess.run(
        ["bash", "-c", _step(workflow, "deploy", "Publish documentation")["run"]],
        env=os.environ
        | GIT_ENV
        | {"RUNNER_TEMP": str(runner_temp), "REPOSITORY_URL": str(remote), "GH_TOKEN": "unused-for-local-remote"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode != 0
    assert _git(remote, "rev-parse", "refs/heads/gh-pages") == previous_pages


@pytest.mark.integration
@pytest.mark.parametrize(("version", "aliases", "latest"), [("dev", "", False), ("0.2.0", "0.2 latest", True)])
def test_local_mike_build_preserves_versions_aliases_and_default(
    workflow, tmp_path, pages_repository, version, aliases, latest
):
    _require_mike()
    source, remote, _main_sha = pages_repository
    previous_pages = _git(source, "rev-parse", "gh-pages")
    _git(source, "switch", "main")
    (source / "mkdocs.yml").write_text("site_name: Test documentation\n")
    (source / "docs").mkdir()
    (source / "docs/index.md").write_text("# Current documentation\n")
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir()
    output = tmp_path / "outputs"
    script = _step(workflow, "build", "Build versioned documentation")["run"]
    script += "\n" + _step(workflow, "build", "Prepare documentation deployment")["run"]
    script = script.replace("uv run mike", shlex.quote(str(Path(sys.executable).with_name("mike"))))
    script = script.replace("uv run python", shlex.quote(sys.executable))
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=source,
        env=os.environ
        | GIT_ENV
        | {
            "DOCS_VERSION": version,
            "DOCS_ALIASES": aliases,
            "SET_LATEST_DEFAULT": str(latest).lower(),
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert _git(remote, "rev-parse", "refs/heads/gh-pages") == previous_pages
    versions = json.loads(_git(source, "show", "gh-pages:versions.json"))
    assert {entry["version"] for entry in versions} == {"0.1.0", version}
    assert set(next(entry["aliases"] for entry in versions if entry["version"] == version)) == set(aliases.split())
    if latest:
        assert "latest" in _git(source, "show", "gh-pages:index.html")
    assert "Current documentation" in _git(source, "show", f"gh-pages:{version}/index.html")
    bundle = runner_temp / "docs-site.bundle"
    assert _git(source, "bundle", "list-heads", str(bundle)) == (
        f"{_git(source, 'rev-parse', 'gh-pages')} refs/heads/gh-pages"
    )
    assert output.read_text().startswith("artifact_name=documentation-deployment-")

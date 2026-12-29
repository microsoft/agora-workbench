"""Owner capture at the activity publisher's queue boundary."""

import asyncio
from unittest.mock import MagicMock

import pytest

from agora_workbench.code_execution import CodeExecutionServer, ServerConfig
from agora_workbench.code_execution.activity_publisher import ActivityPublisher
from agora_workbench.code_execution.auth import create_noop_auth_config
from agora_workbench.code_execution.sessions.context import get_current_user_identity, set_current_user_identity

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def identity_context():
    previous = get_current_user_identity()
    set_current_user_identity(None)
    yield
    set_current_user_identity(previous)


@pytest.mark.parametrize("event_type", ["job_finished", "code_executed", "code_failed", "batch_cancelled"])
def test_server_captures_session_owner_without_request_context(monkeypatch, event_type):
    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(),
    )
    server.session_manager = MagicMock()
    session = MagicMock(user_identity="alice@tenant")
    server.session_manager.get_session.return_value = session
    event = {"type": event_type, "session_id": "alice-session", "user_identity": "bob@tenant"}

    server.activity_publisher.publish_nowait(event)
    session.user_identity = "changed@tenant"

    assert server.activity_publisher._queue[0]["user_identity"] == "alice@tenant"
    assert event["user_identity"] == "bob@tenant"


async def test_concurrent_producers_capture_their_own_request_identity():
    publisher = ActivityPublisher(server_name="test", ui_url="http://activity-ui")

    async def publish_as(owner):
        set_current_user_identity(owner)
        await asyncio.sleep(0)
        publisher.publish_nowait({"type": "tool_search", "query": owner})

    await asyncio.gather(publish_as("alice@tenant"), publish_as("bob@tenant"))
    set_current_user_identity("drain-task@tenant")

    assert {event["query"]: event["user_identity"] for event in publisher._queue} == {
        "alice@tenant": "alice@tenant",
        "bob@tenant": "bob@tenant",
    }


@pytest.mark.parametrize("event_type", ["tool_search", "data_searched", "skill_loaded", "workflow_planned"])
def test_discovery_before_session_creation_keeps_the_request_owner(event_type):
    set_current_user_identity("alice@tenant")
    publisher = ActivityPublisher(
        server_name="test", ui_url="http://activity-ui", session_owner=MagicMock(side_effect=KeyError("not created"))
    )

    publisher.publish_nowait({"type": event_type, "session_id": "transport-session", "user_identity": "bob@tenant"})

    assert publisher._queue[0]["user_identity"] == "alice@tenant"


@pytest.mark.parametrize("failure", [KeyError("closed"), RuntimeError("unavailable")])
def test_unresolvable_session_cannot_supply_an_untrusted_owner(failure):
    set_current_user_identity("another-request@tenant")
    publisher = ActivityPublisher(
        server_name="test", ui_url="http://activity-ui", session_owner=MagicMock(side_effect=failure)
    )

    publisher.publish_nowait({"type": "job_finished", "session_id": "closed", "user_identity": "alice@tenant"})

    assert publisher._queue[0]["user_identity"] is None

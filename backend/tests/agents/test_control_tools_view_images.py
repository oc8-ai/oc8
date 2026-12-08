"""view_images: offered only beside the isolated shell and only to a model that
sees images; its dispatch checks what the shell read and never puts the image
bytes into the tool's text."""

from __future__ import annotations

import base64
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.control_tools import VIEW_IMAGES, execute_control_tool, offered_tools
from oc8.agent.harness.stages.b_authorize import authorize
from oc8.agent.harness.stages.b_risk_tier import classify_tier
from oc8.authz.pdp import Decision, Effect
from oc8.chat.modes import WRITING_CONTROL_TOOLS
from oc8.modelrouter import ToolCall
from tests.agents.test_control_tools_run_shell import _agent, _dept_agent_task_run
from tests.agents.test_view_images import png
from tests.guardrails.runtime_helpers import guardrails_for


def _offered(agent: m.Agent, **kw: Any) -> list[str]:
    return [
        t.name
        for t in offered_tools(agent, assigned_skills=[], active_skills=[], mcp_tools=[], **kw)
    ]


@pytest.mark.parametrize(
    ("kw", "offered"),
    [
        ({}, False),
        ({"offer_run_shell": True}, False),
        ({"offer_view_images": True}, False),
        ({"offer_run_shell": True, "offer_view_images": True}, True),
    ],
)
def test_offered_only_on_the_shell_and_only_with_vision(kw: dict[str, Any], offered: bool) -> None:
    assert (VIEW_IMAGES.name in _offered(_agent(), **kw)) is offered


def test_never_offered_to_the_tenant_assistant() -> None:
    assistant = _agent()
    assistant.is_tenant_assistant = True
    assert VIEW_IMAGES.name not in _offered(assistant, offer_run_shell=True, offer_view_images=True)


def test_it_is_a_read_that_needs_no_connection() -> None:
    assert VIEW_IMAGES.name not in WRITING_CONTROL_TOOLS
    assert classify_tier(VIEW_IMAGES.name, scopes=None, config=None, annotations=None) == "read"
    decision = authorize(
        _agent(),
        ToolCall(id="1", name="view_images", arguments={"paths": ["/workspace/a.png"]}),
        frame={},
        guardrails=guardrails_for({}),
        tier="write",
        input_schema=None,
        connection_key=None,
        tool_scopes=None,
    )
    assert decision.effect is Effect.ALLOW


def test_the_schema_caps_the_paths() -> None:
    paths = VIEW_IMAGES.parameters["properties"]["paths"]
    assert paths["maxItems"] == 4
    assert VIEW_IMAGES.parameters["required"] == ["paths"]


async def _dispatch(app_session: Any, arguments: dict[str, Any], local_result: Any) -> Any:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _dept_agent_task_run(db, tenant)
        return await execute_control_tool(
            db,
            tenant_id=tenant,
            agent=agent,
            task=task,
            tc=ToolCall(id="1", name="view_images", arguments=arguments),
            decision=Decision(Effect.ALLOW),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator=None,
            run_id=run.id,
            local_result=local_result,
        )


@pytest.mark.asyncio
async def test_shows_the_images_and_keeps_their_bytes_out_of_the_text(app_session: Any) -> None:
    data = png(800, 600, pad=500)
    encoded = base64.b64encode(data).decode()
    outcome = await _dispatch(
        app_session,
        {"paths": ["/workspace/tmp/s1.png", "/workspace/tmp/x.png"]},
        {
            "images": [
                {"path": "/workspace/tmp/s1.png", "content_type": "image/png", "data_b64": encoded}
            ],
            "errors": [
                {
                    "path": "/workspace/tmp/x.png",
                    "reason": "'/workspace/tmp/x.png' cannot be opened",
                }
            ],
        },
    )
    assert outcome is not None
    assert outcome.output.startswith("Showing 1 image(s): /workspace/tmp/s1.png (800x600)")
    assert "Not shown: /workspace/tmp/x.png" in outcome.output
    assert encoded[:32] not in outcome.output
    assert outcome.images is not None and [i.data for i in outcome.images] == [data]
    assert outcome.result_detail == {"images": 1, "refused": 1}


@pytest.mark.asyncio
async def test_without_a_local_result_it_is_an_error(app_session: Any) -> None:
    outcome = await _dispatch(app_session, {"paths": ["/workspace/a.png"]}, None)
    assert outcome is not None
    assert outcome.output == "ERROR: view_images was not executed locally by the runtime"
    assert outcome.images is None


@pytest.mark.asyncio
async def test_a_renamed_non_image_is_refused_whatever_the_shell_says(app_session: Any) -> None:
    outcome = await _dispatch(
        app_session,
        {"paths": ["/workspace/tmp/fake.png"]},
        {
            "images": [
                {
                    "path": "/workspace/tmp/fake.png",
                    "content_type": "image/png",
                    "data_b64": base64.b64encode(b"%PDF-1.7 not an image").decode(),
                }
            ]
        },
    )
    assert outcome is not None
    assert outcome.output.startswith("ERROR: no image could be shown.")
    assert "not a PNG, JPEG or WebP image" in outcome.output
    assert outcome.images is None


@pytest.mark.asyncio
async def test_ten_paths_are_refused(app_session: Any) -> None:
    outcome = await _dispatch(
        app_session, {"paths": [f"/workspace/{i}.png" for i in range(10)]}, {"images": []}
    )
    assert outcome is not None
    assert outcome.output == "ERROR: at most 4 images per call; 10 were given"

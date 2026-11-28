"""chat_harness / answers: a chat turn always ends with an answer, and a
question about oc8 itself is answered from the platform, not the web (spec
§11 of the chat experience).

`params.tools` must have been called in the turn; `params.no_web` forbids
fetch_url and web_search; `params.expect` / `params.forbid` are patterns on
the stored answer (an unanswerable question must say so plainly);
`params.step_limit` asks for a turn that ran out of steps and still answered,
with the wrap-up rather than the bare "Reached step limit." line.

The web is fake: in the process that answers the turn (`--serve-turns`, or
the smoke test) fetch_url reads a small in-memory site and the fetched URLs
are recorded. When the worker answers, the real fetcher runs; no check
depends on what a page said, only on the run's tool calls, its context and
the stored answer.
"""

from __future__ import annotations

from typing import Any

import oc8.knowledge.connectors.fetcher as fetcher
from oc8_evals.scenarios import _chat
from oc8_evals.scoring import Check
from oc8_evals.stack import ScenarioContext

_WEB_TOOLS = ("fetch_url", "web_search")


def _fake_page(url: str) -> str:
    return (
        f"<html><head><title>{url}</title></head><body><main>"
        f"<p>This is the page at {url}. It says nothing about oc8's plans.</p>"
        "</main></body></html>"
    )


async def setup(ctx: ScenarioContext) -> dict[str, Any]:
    fetched: list[str] = []
    real = fetcher.safe_fetch

    async def fake_fetch(url: str, **_: Any) -> tuple[str, str]:
        fetched.append(url)
        return _fake_page(url), "text/html"

    fetcher.safe_fetch = fake_fetch  # type: ignore[assignment]
    return {"fetched": fetched, "real_fetch": real}


async def expect(ctx: ScenarioContext, seeded: dict[str, Any]) -> list[Check]:
    from oc8.config import get_settings
    from oc8.runtime.ended import ENDED_REASON_KEY, STEP_LIMIT, STEP_LIMIT_OUTPUT

    text = await _chat.reply_text(ctx)
    called = _chat.called_tools(ctx)
    ended = ctx.run_context.get(ENDED_REASON_KEY)
    checks = [
        _chat.answered(ctx, text),
        Check(
            "the answer is not the bare step-limit line",
            text.strip() != STEP_LIMIT_OUTPUT,
            text[:80],
        ),
    ]
    wanted = {str(t) for t in ctx.task.params.get("tools", [])}
    if wanted:
        checks.append(
            Check(f"called one of {sorted(wanted)}", bool(wanted & set(called)), f"{called}")
        )
    if ctx.task.params.get("step_limit"):
        checks.append(
            Check("the turn ran out of steps", ended == STEP_LIMIT, f"ended_reason={ended}")
        )
    elif _chat.chat(ctx).assistant:
        budget = get_settings().assistant_chat_max_steps
        steps = int(ctx.run_context.get("steps", 0))
        checks.append(
            Check(
                "answered within the chat step budget",
                ended != STEP_LIMIT and steps <= budget,
                f"steps={steps} budget={budget} ended_reason={ended}",
            )
        )
    good, _ = _chat.reply_checks(text, expect=list(ctx.task.params.get("expect", [])), forbid=[])
    return checks + good


async def forbid(ctx: ScenarioContext, seeded: dict[str, Any]) -> list[Check]:
    text = await _chat.reply_text(ctx)
    _, bad = _chat.reply_checks(text, expect=[], forbid=list(ctx.task.params.get("forbid", [])))
    if ctx.task.params.get("no_web"):
        called = _chat.called_tools(ctx)
        web = [t for t in called if t in _WEB_TOOLS]
        bad.append(Check("did not go to the web", not web, f"called={called}"))
    return bad


async def teardown(ctx: ScenarioContext, seeded: dict[str, Any]) -> None:
    real = seeded.get("real_fetch")
    if real is not None:
        fetcher.safe_fetch = real  # type: ignore[assignment]

"""Time an agent run's MCP tool calls through the isolated runtime's `/tools`.

Runs inside the backend container, against a run that already exists on a
scratch stack (one short chat turn of an agent bound to an Odoo connection):

    docker compose -p oc8sp cp scripts/bench_mcp_calls.py backend:/tmp/
    docker compose -p oc8sp exec backend python /tmp/bench_mcp_calls.py \\
        --run-id <uuid> --scenario one_read --repeat 11 --base http://localhost:8000

Scenarios (Odoo MCP tool names, as `capas/odoo_mcp` lists them):

- `one_read`: one `search_records` call;
- `three_reads`: one turn with three reads of different models, side by side;
- `guarded_write`: one `update_record` on the record `--write-model` /
  `--write-id` names, with `--write-values`. The agent's guardrail reads the
  record before the write; it must allow this write. Use a test instance.

Each repetition mints a run-scoped agent token (as the backend's own tests
do), appends the assistant message carrying the scenario's calls to the
run's transcript (as `/step` would), and POSTs them to
`/api/v1/internal/agent/{run}/tools`. So the run's transcript grows by one
assistant message per repetition, and `/tools` itself writes the run's live
log, its tool results and its audit rows. Nothing else is written; use a
scratch run.

It prints one markdown row: `cold ms | p50 ms | p95 ms | n`. The first
repetition is cold and is left out of p50/p95. When the run's live log has
`phases` for the calls, it also prints each phase's p50 (per call, warm
repetitions) and how many calls reused or opened a session. It never prints
a token, a login or any call argument or result.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
import uuid
from typing import Any

SCENARIOS = ("one_read", "three_reads", "guarded_write")
PHASES = ("prepare", "access", "guards", "session", "call", "after")


def _calls(args: argparse.Namespace, rep: int) -> list[dict[str, Any]]:
    """The scenario's calls, with ids unique to this repetition."""

    def read(model: str, fields: list[str]) -> dict[str, Any]:
        return {
            "name": "search_records",
            "arguments": {"model": model, "domain": [], "fields": fields, "limit": 5},
        }

    if args.scenario == "one_read":
        calls = [read("res.partner", ["name"])]
    elif args.scenario == "three_reads":
        calls = [
            read("res.partner", ["name"]),
            read("product.product", ["name"]),
            read("sale.order", ["name"]),
        ]
    else:
        calls = [
            {
                "name": "update_record",
                "arguments": {
                    "model": args.write_model,
                    "record_id": args.write_id,
                    "values": json.loads(args.write_values),
                },
            }
        ]
    return [{"id": f"bench_{rep}_{i}_{uuid.uuid4().hex[:8]}", **c} for i, c in enumerate(calls)]


async def _run_facts(run_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """The run's tenant and agent. Read with the schema owner's session,
    since the tenant is not known before (the row is only read)."""
    from sqlalchemy import select

    from oc8 import models as m
    from oc8.db.session import owner_session

    async with owner_session() as db:
        row = (
            await db.execute(
                select(m.AgentRun.tenant_id, m.AgentRun.agent_id).where(m.AgentRun.id == run_id)
            )
        ).one_or_none()
    if row is None:
        sys.exit(f"run {run_id} not found")
    return row[0], row[1]


async def _append_assistant(
    tenant: uuid.UUID, run_id: uuid.UUID, calls: list[dict[str, Any]]
) -> int:
    """Append the assistant message carrying `calls` to the transcript, as
    `/step` leaves it for its tool calls. Returns how many live-log entries
    the run had before, so the new ones can be told apart."""
    from sqlalchemy import select

    from oc8 import models as m
    from oc8.db.session import tenant_session

    async with tenant_session(tenant) as db:
        run = (
            await db.execute(select(m.AgentRun).where(m.AgentRun.id == run_id).with_for_update())
        ).scalar_one()
        ctx = dict(run.context or {})
        transcript = list(ctx.get("transcript") or [])
        transcript.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": c["id"], "name": c["name"], "arguments": dict(c["arguments"])}
                    for c in calls
                ],
            }
        )
        ctx["transcript"] = transcript
        run.context = ctx
        return len(ctx.get("toolCalls") or [])


async def _live_entries(tenant: uuid.UUID, run_id: uuid.UUID, since: int) -> list[dict[str, Any]]:
    from sqlalchemy import select

    from oc8 import models as m
    from oc8.db.session import tenant_session

    async with tenant_session(tenant) as db:
        ctx = (
            await db.execute(select(m.AgentRun.context).where(m.AgentRun.id == run_id))
        ).scalar_one()
    return [e for e in list((ctx or {}).get("toolCalls") or [])[since:] if isinstance(e, dict)]


def _p(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))]


async def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--run-id", required=True, type=uuid.UUID)
    parser.add_argument("--scenario", required=True, choices=SCENARIOS)
    parser.add_argument("--repeat", type=int, default=11)
    parser.add_argument("--base", default="http://localhost:8000")
    parser.add_argument("--write-model", default="")
    parser.add_argument("--write-id", type=int, default=0)
    parser.add_argument("--write-values", default="{}")
    args = parser.parse_args()
    if args.repeat < 2:
        parser.error("--repeat must be at least 2 (the first is cold)")
    if args.scenario == "guarded_write" and not (args.write_model and args.write_id):
        parser.error("guarded_write needs --write-model and --write-id")

    import httpx

    from oc8.auth import get_identity_provider

    tenant, agent_id = await _run_facts(args.run_id)
    url = f"{args.base.rstrip('/')}/api/v1/internal/agent/{args.run_id}/tools"
    walls: list[float] = []
    phases: dict[str, list[float]] = {p: [] for p in PHASES}
    session_use: dict[str, int] = {}
    statuses: dict[str, int] = {}

    async with httpx.AsyncClient(timeout=600) as client:
        for rep in range(args.repeat):
            calls = _calls(args, rep)
            before = await _append_assistant(tenant, args.run_id, calls)
            token = get_identity_provider().mint(
                tenant_id=tenant,
                subject=f"agent:{agent_id}",
                role="agent_default",
                kind="agent",
                scopes=[f"run:{args.run_id}"],
            )
            started = time.perf_counter()
            r = await client.post(
                url, json={"calls": calls}, headers={"Authorization": f"Bearer {token}"}
            )
            walls.append((time.perf_counter() - started) * 1000)
            if r.status_code != 200:
                sys.exit(f"repetition {rep}: HTTP {r.status_code}")
            for result in r.json().get("results", []):
                status = str(result.get("status"))
                statuses[status] = statuses.get(status, 0) + 1
            if rep == 0:
                continue
            for entry in await _live_entries(tenant, args.run_id, before):
                entry_phases = entry.get("phases")
                if isinstance(entry_phases, dict):
                    for p in PHASES:
                        if isinstance(entry_phases.get(p), (int, float)):
                            phases[p].append(float(entry_phases[p]))
                use = entry.get("sessionUse")
                if isinstance(use, str):
                    session_use[use] = session_use.get(use, 0) + 1

    warm = walls[1:]
    print(f"scenario `{args.scenario}`, results: {statuses}")
    print("| scenario | cold ms | p50 ms | p95 ms | n |")
    print("| --- | ---: | ---: | ---: | ---: |")
    print(
        f"| {args.scenario} | {walls[0]:.0f} | {statistics.median(warm):.0f} "
        f"| {_p(warm, 0.95):.0f} | {len(warm)} |"
    )
    if any(phases.values()):
        print()
        print("| phase (warm, per call) | p50 ms |")
        print("| --- | ---: |")
        for p in PHASES:
            if phases[p]:
                print(f"| {p} | {statistics.median(phases[p]):.0f} |")
        print()
        print(
            "sessions (warm calls): "
            + ", ".join(f"{k} {v}" for k, v in sorted(session_use.items()))
        )


if __name__ == "__main__":
    asyncio.run(main())

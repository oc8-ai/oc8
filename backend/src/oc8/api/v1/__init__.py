"""/api/v1 router aggregation."""

from __future__ import annotations

from fastapi import APIRouter

from oc8.api.v1 import (
    agent_batches,
    agent_guardrails,
    agent_memory,
    agent_templates,
    agent_tests,
    agent_tool_access,
    agents,
    agents_write,
    api_keys,
    approvals,
    audit,
    auth,
    backup,
    boards,
    budgets,
    capas,
    catalog,
    channels,
    chat,
    chat_audio,
    chat_context,
    chat_direct_access,
    chat_live,
    clarifications,
    connections,
    contracts,
    copilot,
    copilot_builder,
    copilot_member,
    copilot_solutions,
    credentials,
    dashboard,
    data_rights,
    decision_settings,
    departments,
    directory,
    events,
    feed,
    files,
    flow_triggers,
    flows,
    governance,
    handoffs,
    i18n,
    knowledge,
    kpis,
    mcp,
    mcp_logins,
    members,
    model_prices,
    notifications,
    oauth,
    onboarding,
    personal_departments,
    preview_settings,
    reconciliation,
    record_links,
    reports,
    roles,
    rule_suggestions,
    run,
    run_inputs,
    runtimes,
    secrets,
    settings,
    skills_write,
    speech_settings,
    systems,
    tasks,
    tool_allow_rules,
    totp,
    triggers,
    two_factor,
    webhooks,
    world,
    world_own,
    world_watch,
)

api_router = APIRouter()
api_router.include_router(auth.router, tags=["auth"])
api_router.include_router(totp.router, tags=["auth"])
api_router.include_router(two_factor.router, tags=["auth"])
api_router.include_router(i18n.router, tags=["i18n"])
api_router.include_router(api_keys.router, tags=["settings"])
api_router.include_router(departments.router, tags=["departments"])
api_router.include_router(personal_departments.router, tags=["departments"])
api_router.include_router(onboarding.router, tags=["onboarding"])
api_router.include_router(agents.router, tags=["agents"])
api_router.include_router(agents_write.router, tags=["agents"])
api_router.include_router(agent_memory.router, tags=["agents"])
api_router.include_router(agent_guardrails.router, tags=["agents"])
api_router.include_router(rule_suggestions.router, tags=["agents"])
api_router.include_router(agent_templates.router, tags=["agents"])
api_router.include_router(agent_tool_access.router, tags=["agents"])
api_router.include_router(agent_batches.router, tags=["agents"])
api_router.include_router(agent_tests.router, tags=["agents"])
api_router.include_router(boards.router, tags=["boards"])
api_router.include_router(catalog.router, tags=["catalog"])
api_router.include_router(model_prices.router, tags=["catalog"])
api_router.include_router(reconciliation.router, tags=["catalog"])
api_router.include_router(channels.router, tags=["channels"])
api_router.include_router(chat.router, tags=["chat"])
api_router.include_router(chat_audio.router, tags=["chat"])
api_router.include_router(chat_context.router, tags=["chat"])
api_router.include_router(chat_direct_access.router, tags=["chat"])
api_router.include_router(files.router, tags=["files"])
api_router.include_router(skills_write.router, tags=["skills"])
api_router.include_router(budgets.router, tags=["budgets"])
api_router.include_router(knowledge.router, tags=["knowledge"])
api_router.include_router(feed.router, tags=["feed"])
api_router.include_router(approvals.router, tags=["approvals"])
api_router.include_router(clarifications.router, tags=["approvals"])
api_router.include_router(tool_allow_rules.router, tags=["approvals"])
api_router.include_router(tasks.router, tags=["tasks"])
api_router.include_router(members.router, tags=["members"])
api_router.include_router(mcp.router, tags=["mcp"])
api_router.include_router(mcp_logins.router, tags=["mcp"])
api_router.include_router(notifications.router, tags=["notifications"])
api_router.include_router(dashboard.router, tags=["dashboard"])
api_router.include_router(oauth.router, tags=["oauth"])
api_router.include_router(connections.router, tags=["connections"])
api_router.include_router(systems.router, tags=["connections"])
api_router.include_router(capas.router, tags=["capas"])
api_router.include_router(roles.router, tags=["roles"])
api_router.include_router(run.router, tags=["run"])
api_router.include_router(run_inputs.router, tags=["run"])
api_router.include_router(chat_live.router, tags=["chat"])
api_router.include_router(reports.router, tags=["reports"])
api_router.include_router(runtimes.router, tags=["runtimes"])
# internal_agent is deliberately NOT included here: the operator API refuses
# agent tokens as a whole (see main.py), and this is the one path under
# /api/v1 that an agent token legitimately uses. It is mounted on the app
# directly so that exception is visible in one place instead of implied.
api_router.include_router(settings.router, tags=["settings"])
api_router.include_router(preview_settings.router, tags=["settings"])
api_router.include_router(speech_settings.router, tags=["settings"])
api_router.include_router(decision_settings.router, tags=["settings"])
api_router.include_router(events.router, tags=["events"])
api_router.include_router(handoffs.router, tags=["handoffs"])
api_router.include_router(contracts.router, tags=["contracts"])
api_router.include_router(copilot.router, tags=["copilot"])
api_router.include_router(copilot_member.router, tags=["copilot"])
api_router.include_router(copilot_builder.router, tags=["copilot"])
api_router.include_router(copilot_solutions.router, tags=["copilot"])
api_router.include_router(flows.router, tags=["flows"])
api_router.include_router(flow_triggers.router, tags=["flows"])
api_router.include_router(data_rights.router, tags=["data-rights"])
api_router.include_router(world.router, tags=["world"])
api_router.include_router(world_own.router, tags=["world"])
api_router.include_router(world_watch.router, tags=["world"])
api_router.include_router(directory.router, tags=["directory"])
api_router.include_router(governance.router, tags=["governance"])
api_router.include_router(triggers.router, tags=["triggers"])
api_router.include_router(webhooks.router, tags=["webhooks"])
api_router.include_router(secrets.router, tags=["secrets"])
api_router.include_router(credentials.router, tags=["credentials"])
api_router.include_router(audit.router, tags=["audit"])
api_router.include_router(backup.router, tags=["backup"])
api_router.include_router(kpis.router, tags=["kpis"])
api_router.include_router(record_links.router, tags=["records"])

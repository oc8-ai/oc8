import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { applyEvent, mcpTestLogKey, runLiveAnswerKey } from "@/lib/live/apply-event";
import type { RealtimeEvent } from "@/lib/live/types";

function event(type: string, data: Record<string, unknown>): RealtimeEvent {
  return { id: "e1", type, tenantid: "t1", time: "2026-08-21T00:00:00Z", source: "test", data };
}

describe("run.component_rendered", () => {
  it("appends a rendered component to the run's cache entry", () => {
    const qc = new QueryClient();
    qc.setQueryData(["run", "r1"], { id: "r1", state: "running", steps: 1, toolCalls: [] });

    applyEvent(
      qc,
      event("run.component_rendered", {
        run_id: "r1",
        component_key: "record_card",
        props: { title: "Acme" },
      }),
    );

    const run = qc.getQueryData(["run", "r1"]) as { components?: Array<Record<string, unknown>> };
    expect(run.components).toEqual([{ componentKey: "record_card", props: { title: "Acme" } }]);
  });

  it("appends rather than replaces on a second event", () => {
    const qc = new QueryClient();
    qc.setQueryData(["run", "r1"], {
      id: "r1",
      state: "running",
      steps: 1,
      toolCalls: [],
      components: [{ componentKey: "record_card", props: { title: "First" } }],
    });

    applyEvent(
      qc,
      event("run.component_rendered", {
        run_id: "r1",
        component_key: "record_card",
        props: { title: "Second" },
      }),
    );

    const run = qc.getQueryData(["run", "r1"]) as { components?: Array<Record<string, unknown>> };
    expect(run.components).toHaveLength(2);
  });

  it("does nothing for a run that is not in the cache", () => {
    const qc = new QueryClient();
    applyEvent(
      qc,
      event("run.component_rendered", {
        run_id: "unknown",
        component_key: "record_card",
        props: {},
      }),
    );
    expect(qc.getQueryData(["run", "unknown"])).toBeUndefined();
  });
});

describe("run.todos_updated", () => {
  it("replaces the run's todos wholesale", () => {
    const qc = new QueryClient();
    qc.setQueryData(["run", "r1"], {
      id: "r1",
      state: "running",
      steps: 1,
      toolCalls: [],
      todos: [{ content: "First", status: "pending" }],
    });

    applyEvent(
      qc,
      event("run.todos_updated", {
        run_id: "r1",
        todos: [
          { content: "First", status: "completed" },
          { content: "Second", status: "in_progress" },
        ],
      }),
    );

    const run = qc.getQueryData(["run", "r1"]) as { todos?: Array<Record<string, unknown>> };
    expect(run.todos).toEqual([
      { content: "First", status: "completed" },
      { content: "Second", status: "in_progress" },
    ]);
  });

  it("does nothing for a run that is not in the cache", () => {
    const qc = new QueryClient();
    applyEvent(
      qc,
      event("run.todos_updated", {
        run_id: "unknown",
        todos: [{ content: "First", status: "pending" }],
      }),
    );
    expect(qc.getQueryData(["run", "unknown"])).toBeUndefined();
  });
});

describe("run.tool_call", () => {
  it("appends one tool call to the run's toolCalls array", () => {
    const qc = new QueryClient();
    qc.setQueryData(["run", "r1"], { id: "r1", state: "running", steps: 1, toolCalls: [] });

    applyEvent(
      qc,
      event("run.tool_call", {
        run_id: "r1",
        call: { tool: "search_record", arguments: { model: "res.partner" }, result: "3 found" },
      }),
    );

    const run = qc.getQueryData(["run", "r1"]) as { toolCalls?: Array<Record<string, unknown>> };
    expect(run.toolCalls).toEqual([
      { tool: "search_record", arguments: { model: "res.partner" }, result: "3 found" },
    ]);
  });

  it("appends rather than replaces on a second event", () => {
    const qc = new QueryClient();
    qc.setQueryData(["run", "r1"], {
      id: "r1",
      state: "running",
      steps: 1,
      toolCalls: [{ tool: "search_record", arguments: {}, result: "first" }],
    });

    applyEvent(
      qc,
      event("run.tool_call", {
        run_id: "r1",
        call: { tool: "get_record", arguments: {}, result: "second" },
      }),
    );

    const run = qc.getQueryData(["run", "r1"]) as { toolCalls?: Array<Record<string, unknown>> };
    expect(run.toolCalls).toHaveLength(2);
  });

  it("does nothing for a run that is not in the cache", () => {
    const qc = new QueryClient();
    applyEvent(
      qc,
      event("run.tool_call", { run_id: "unknown", call: { tool: "x", arguments: {}, result: "" } }),
    );
    expect(qc.getQueryData(["run", "unknown"])).toBeUndefined();
  });
});

describe("run.token_delta", () => {
  it("starts the live answer on the first fragment", () => {
    const qc = new QueryClient();
    qc.setQueryData(["run", "r1"], { id: "r1", state: "running", steps: 1, toolCalls: [] });

    applyEvent(qc, event("run.token_delta", { run_id: "r1", text: "Hal" }));

    const run = qc.getQueryData(["run", "r1"]) as { liveAnswer?: string };
    expect(run.liveAnswer).toBe("Hal");
  });

  it("concatenates rather than replacing on a second event", () => {
    const qc = new QueryClient();
    qc.setQueryData(["run", "r1"], {
      id: "r1",
      state: "running",
      steps: 1,
      toolCalls: [],
      liveAnswer: "Hal",
    });

    applyEvent(qc, event("run.token_delta", { run_id: "r1", text: "lo" }));

    const run = qc.getQueryData(["run", "r1"]) as { liveAnswer?: string };
    expect(run.liveAnswer).toBe("Hallo");
  });

  it("starts a new paragraph for the text of the next step", () => {
    const qc = new QueryClient();
    qc.setQueryData(["run", "r1"], { id: "r1", state: "running", steps: 1, toolCalls: [] });

    applyEvent(qc, event("run.token_delta", { run_id: "r1", step: 1, text: "Als Karte " }));
    applyEvent(qc, event("run.token_delta", { run_id: "r1", step: 1, text: "vor." }));
    applyEvent(qc, event("run.token_delta", { run_id: "r1", step: 3, text: "Die Daten" }));
    applyEvent(qc, event("run.token_delta", { run_id: "r1", step: 3, text: " sind gut." }));

    const run = qc.getQueryData(["run", "r1"]) as { liveAnswer?: string };
    expect(run.liveAnswer).toBe("Als Karte vor.\n\nDie Daten sind gut.");
    expect(qc.getQueryData(runLiveAnswerKey("r1"))).toBe("Als Karte vor.\n\nDie Daten sind gut.");
  });

  it("adds no break before a step's first text when nothing came before", () => {
    const qc = new QueryClient();
    qc.setQueryData(["run", "r1"], { id: "r1", state: "running", steps: 1, toolCalls: [] });

    applyEvent(qc, event("run.token_delta", { run_id: "r1", step: 2, text: "Hallo" }));

    const run = qc.getQueryData(["run", "r1"]) as { liveAnswer?: string };
    expect(run.liveAnswer).toBe("Hallo");
  });

  it("does nothing for a run that is not in the cache", () => {
    const qc = new QueryClient();
    applyEvent(qc, event("run.token_delta", { run_id: "unknown", text: "x" }));
    expect(qc.getQueryData(["run", "unknown"])).toBeUndefined();
  });
});

describe("run.reasoning_delta", () => {
  it("concatenates fragments of the same step", () => {
    const qc = new QueryClient();
    qc.setQueryData(["run", "r1"], { id: "r1", state: "running", steps: 1, toolCalls: [] });

    applyEvent(qc, event("run.reasoning_delta", { run_id: "r1", step: 1, text: "Let me " }));
    applyEvent(qc, event("run.reasoning_delta", { run_id: "r1", step: 1, text: "think." }));

    const run = qc.getQueryData(["run", "r1"]) as { liveReasoning?: unknown };
    expect(run.liveReasoning).toEqual({ step: 1, text: "Let me think." });
  });

  it("starts over when the next step begins", () => {
    const qc = new QueryClient();
    qc.setQueryData(["run", "r1"], {
      id: "r1",
      state: "running",
      steps: 1,
      toolCalls: [],
      liveReasoning: { step: 1, text: "old" },
    });

    applyEvent(qc, event("run.reasoning_delta", { run_id: "r1", step: 2, text: "new" }));

    const run = qc.getQueryData(["run", "r1"]) as { liveReasoning?: unknown };
    expect(run.liveReasoning).toEqual({ step: 2, text: "new" });
  });

  it("does nothing for a run that is not in the cache", () => {
    const qc = new QueryClient();
    applyEvent(qc, event("run.reasoning_delta", { run_id: "unknown", step: 1, text: "x" }));
    expect(qc.getQueryData(["run", "unknown"])).toBeUndefined();
  });
});

describe("mcp.test.log", () => {
  it("appends the first line even with no prior cache entry", () => {
    const qc = new QueryClient();

    applyEvent(
      qc,
      event("mcp.test.log", { connection_id: "c1", step: "spawn", message: "Starting session…" }),
    );

    expect(qc.getQueryData(mcpTestLogKey("c1"))).toEqual([
      { step: "spawn", message: "Starting session…" },
    ]);
  });

  it("appends rather than replaces on a second event", () => {
    const qc = new QueryClient();
    qc.setQueryData(mcpTestLogKey("c1"), [{ step: "spawn", message: "Starting session…" }]);

    applyEvent(
      qc,
      event("mcp.test.log", {
        connection_id: "c1",
        step: "handshake",
        message: "Handshake complete.",
      }),
    );

    expect(qc.getQueryData(mcpTestLogKey("c1"))).toEqual([
      { step: "spawn", message: "Starting session…" },
      { step: "handshake", message: "Handshake complete." },
    ]);
  });

  it("keeps a second connection's log separate", () => {
    const qc = new QueryClient();
    qc.setQueryData(mcpTestLogKey("c1"), [{ step: "spawn", message: "Starting session…" }]);

    applyEvent(
      qc,
      event("mcp.test.log", { connection_id: "c2", step: "spawn", message: "Starting session…" }),
    );

    expect(qc.getQueryData(mcpTestLogKey("c1"))).toHaveLength(1);
    expect(qc.getQueryData(mcpTestLogKey("c2"))).toHaveLength(1);
  });
});

describe("copilot.profile", () => {
  it("invalidates profile on copilot profile event", () => {
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");

    applyEvent(qc, event("copilot.profile", { member_id: "m" }));

    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["copilot", "profile"] });
  });
});

describe("copilot.responsibility", () => {
  it("invalidates responsibilities and profile on copilot responsibility event", () => {
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");

    applyEvent(qc, event("copilot.responsibility", { member_id: "m" }));

    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["copilot", "responsibilities"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["copilot", "profile"] });
  });
});

describe("copilot.followup", () => {
  it("invalidates followups on copilot followup event", () => {
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");

    applyEvent(qc, event("copilot.followup", { member_id: "m" }));

    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["copilot", "followups"] });
  });
});

describe("run.status and copilot profile/delegations", () => {
  it("invalidates copilot profile and delegations on every run.status event", () => {
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");

    applyEvent(qc, event("run.status", { run_id: "r1", state: "running", phase: "execution" }));

    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["copilot", "profile"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["copilot", "delegations"] });
  });

  it("invalidates copilot profile and delegations even on non-terminal states", () => {
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");

    applyEvent(
      qc,
      event("run.status", { run_id: "r1", state: "waiting_for_input", phase: "execution" }),
    );

    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["copilot", "profile"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["copilot", "delegations"] });
    // The chat's question card reads pendingQuestion from the session detail.
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["chat", "session"] });
  });
});

describe("run.status and the copilot work panel", () => {
  it("invalidates responsibilities and follow-ups on every run.status event", () => {
    for (const state of ["running", "done"]) {
      const qc = new QueryClient();
      const invalidateSpy = vi.spyOn(qc, "invalidateQueries");

      applyEvent(qc, event("run.status", { run_id: "r1", state, phase: "execution" }));

      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["copilot", "responsibilities"] });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["copilot", "followups"] });
    }
  });
});

describe("agent.rule_suggestion", () => {
  it("refetches the agent's suggestions, rules and the approvals", () => {
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");
    applyEvent(qc, event("agent.rule_suggestion", { agent_id: "a1" }));
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["agents", "a1", "rule-suggestions"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["agents", "a1", "guardrails"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["approvals"] });
  });

  it("ignores an event without an agent", () => {
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");
    applyEvent(qc, event("agent.rule_suggestion", {}));
    expect(invalidateSpy).not.toHaveBeenCalled();
  });
});

describe("the person's own cards", () => {
  it.each(["approval.created", "approval.decided", "approval.updated"])(
    "are fetched again on %s",
    (type) => {
      const qc = new QueryClient();
      const invalidateSpy = vi.spyOn(qc, "invalidateQueries");
      applyEvent(qc, event(type, { approval_id: "a1" }));
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["direct-access"] });
    },
  );
});

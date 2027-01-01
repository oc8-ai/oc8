import type { QueryClient } from "@tanstack/react-query";

import type { Agent, ActivityItem } from "@/lib/mock-data";
import type { RealtimeEvent } from "@/lib/live/types";
import type { RunComponentDTO } from "@/lib/hooks";
import { notificationKeys } from "@/lib/notifications-api";

// Query keys that carry live-updatable data (resynced on reconnect).
export const liveQueryKeys: readonly unknown[][] = [
  ["agents"],
  ["activity"],
  ["approvals", "pending"],
  ["direct-access"],
  ["clarifications"],
  ["handoffs"],
  ["flow-runs"],
  ["flow-run"],
  ["runs"],
  ["supervision-interventions"],
  ["departments"],
  ["copilot", "profile"],
  ["copilot", "responsibilities"],
  ["copilot", "followups"],
  ["copilot", "delegations"],
  ["copilot", "notes"],
  // The chat no longer polls: a turn whose "chat.message_created" arrived
  // while the socket was down only shows up through this resync.
  ["chat", "messages"],
  ["chat", "session"],
  ["chat", "sessions"],
  // The Live tab: runs that started or ended, inputs a run read, while down.
  ["chat", "live"],
  ["run-steering"],
  // The bell: a notification created while the socket was down.
  [...notificationKeys.all],
];

export interface McpTestLogLine {
  step: string;
  message: string;
}

// Not in liveQueryKeys above: unlike those, this cache entry has no backing
// GET endpoint to resync from on reconnect -- it exists only while a "Test
// connection" log drawer is open, reset by the caller (McpTestLogDrawer)
// each time a new test starts.
export function mcpTestLogKey(connectionId: string): unknown[] {
  return ["mcp-test-log", connectionId];
}

/** The state the last "run.status" event announced for a run. */
export interface RunLiveState {
  state: string;
  phase: string | null;
}

// Not in liveQueryKeys either: written only by the "run.status" patcher below,
// read by useRun (lib/hooks.ts) over every fetch, and dropped on reconnect,
// when an event may have been missed and the server is the better source again.
export function runLiveStateKey(runId: string): unknown[] {
  return ["run-live-state", runId];
}

// The answer's fragments as they streamed, kept apart from the run like
// runLiveStateKey: a fragment can land before the run's first GET has
// answered (an in-process run starts streaming within a second), and the
// run's own cache entry does not exist yet to take it. useTurnRun lays this
// over its fetch, so the answer never starts mid-sentence.
export function runLiveAnswerKey(runId: string): unknown[] {
  return ["run-live-answer", runId];
}

// The step the answer's last fragment belonged to (`run.token_delta`'s
// `step`): a fragment of another step starts a new paragraph.
function runLiveAnswerStepKey(runId: string): unknown[] {
  return ["run-live-answer-step", runId];
}

/** `text` after `prev`, a new paragraph when it opens another step: the
 *  model's text before a tool call and after it are two passages, and
 *  run together they read "…vor.Die …". */
function appendAnswer(prev: string, text: string, newStep: boolean): string {
  if (!newStep || prev.trim() === "" || prev.endsWith("\n\n")) return prev + text;
  return prev + (prev.endsWith("\n") ? "\n" : "\n\n") + text.replace(/^[ \t]+/, "");
}

type Patcher = (qc: QueryClient, data: Record<string, unknown>) => void;

// liveTimelineKey (lib/conversation-api.ts) without its `allRuns` flag: both
// of the agent's timelines. Spelled out here, as that module imports this one.
const agentLiveKey = (agentId: string) => ["chat", "live", agentId];

/** How long a Live timeline refetch waits for more of the same agent's
 *  events. A batch's rows or a colleague's run the reader's timeline never
 *  shows announce every transition; one refetch per window serves them all,
 *  and the agent.status + run.status of one webhook start collapse into one. */
export const LIVE_REFETCH_WINDOW_MS = 1_500;
/** Pending refetch timers per QueryClient, then per agent: a second client
 *  (a logout and login within the window) has windows of its own. */
const liveRefetchTimers = new WeakMap<QueryClient, Map<string, ReturnType<typeof setTimeout>>>();

/** Refetch the agent's Live timelines once the window has passed (trailing).
 *  A later event schedules the next window, so a run still unseen then is
 *  looked for again. */
function refetchLiveSoon(qc: QueryClient, agentId: string): void {
  let timers = liveRefetchTimers.get(qc);
  if (!timers) {
    timers = new Map();
    liveRefetchTimers.set(qc, timers);
  }
  if (timers.has(agentId)) return;
  const own = timers;
  own.set(
    agentId,
    setTimeout(() => {
      own.delete(agentId);
      void qc.invalidateQueries({ queryKey: agentLiveKey(agentId) });
    }, LIVE_REFETCH_WINDOW_MS),
  );
}

/** Whether any loaded Live timeline of the agent already shows this run. */
function liveShowsRun(qc: QueryClient, agentId: string, runId: string): boolean {
  return qc
    .getQueriesData<{ pages?: Array<{ items?: Array<{ run?: { id?: string } | null }> }> }>({
      queryKey: agentLiveKey(agentId),
    })
    .some(([, data]) =>
      data?.pages?.some((page) => page.items?.some((item) => item.run?.id === runId)),
    );
}

const patchers: Record<string, Patcher> = {
  "run.status": (qc, d) => {
    const runId = d.run_id as string | undefined;
    if (runId && typeof d.state === "string") {
      const live: RunLiveState = {
        state: d.state,
        phase: (d.phase as string | null | undefined) ?? null,
      };
      // Kept apart from the run itself, and written even when the run is not
      // cached yet: the event can land while the first GET /runs/{id} is still
      // in flight, and that GET can answer with the state from BEFORE this
      // transition -- the executor publishes it before it commits, and an
      // in-process run commits only when it ends. useRun lays this over every
      // fetch, so a poll can no longer put a running run back to "queued".
      qc.setQueryData(runLiveStateKey(runId), live);
      qc.setQueryData(["run", runId], (prev: unknown) =>
        prev ? { ...(prev as object), state: live.state, phase: live.phase } : prev,
      );
    }
    // A run the agent's Live tab does not show yet -- a webhook or a
    // schedule started it while the tab was open, maybe beside a run that
    // already runs (no agent.status then): refetch the timeline (throttled),
    // and the conversation then watches the new run's events. A run already
    // shown follows its own events, so its steps cost no refetch.
    const agentId = d.agent_id as string | undefined;
    if (agentId && runId && !liveShowsRun(qc, agentId, runId)) refetchLiveSoon(qc, agentId);
    // The list a state filter selects from -- a run that just parked or just
    // finished belongs in a different bucket than a moment ago.
    qc.invalidateQueries({ queryKey: ["runs"] });
    // The copilot's status (activeCount, status field) follows runs live on every state change.
    qc.invalidateQueries({ queryKey: ["copilot", "profile"] });
    qc.invalidateQueries({ queryKey: ["copilot", "delegations"] });
    // A dot tool's own copilot.* event is published before its run commits, so
    // the refetch it triggers can miss the change; the run's next status
    // event lands after the commit and keeps the work panel current.
    qc.invalidateQueries({ queryKey: ["copilot", "responsibilities"] });
    qc.invalidateQueries({ queryKey: ["copilot", "followups"] });
    // terminal states free the agent -> reflect in the agents list (mirrors the
    // old useRun poll's terminal-state agents invalidation)
    if (d.state === "done" || d.state === "failed" || d.state === "interrupted") {
      qc.invalidateQueries({ queryKey: ["agents"] });
      // The answer lands as a chat message in the same commit that ends the
      // run; chat.message_created normally says so, this is the backstop.
      qc.invalidateQueries({ queryKey: ["chat", "session"] });
      qc.invalidateQueries({ queryKey: ["chat", "messages"] });
      // The server may have withheld this run's deltas while a watch's access
      // re-check was failing (backend realtime/manager.py), so what streamed in
      // can be short. The persisted run is complete once it has ended.
      if (runId) qc.invalidateQueries({ queryKey: ["run", runId] });
      // The Live tab's timeline carries the run's final output and state.
      qc.invalidateQueries({ queryKey: ["chat", "live"] });
      if (runId) qc.invalidateQueries({ queryKey: ["run-steering", runId] });
    }
    // A run parking on a question is the only signal that a clarification
    // appeared — there is no `clarification.created` event. Narrowed to that one
    // state on purpose: `run.status` fires on every transition, and refetching
    // the workspace queue on all of them would be a request per step.
    if (d.state === "waiting_for_input") {
      qc.invalidateQueries({ queryKey: ["clarifications"] });
      // The chat's session detail carries the parked question (pendingQuestion)
      // its QuestionCard shows above the composer.
      qc.invalidateQueries({ queryKey: ["chat", "session"] });
    }
  },
  // Incremental container stdout, fired by the three containerized runtimes
  // (opencode/codex/claude_code) from inside their poll loop -- see
  // plugins/*/runtime/runtime.py's tail_new_lines() call sites and
  // backend/src/oc8/realtime/emit.py's publish_run_output_delta. Appended,
  // never replacing what is already cached: a page load starts with no
  // transcript (this event is not replayed from history), so LiveLog only
  // ever shows what arrived while it was open.
  "run.output_delta": (qc, d) => {
    const runId = d.run_id as string | undefined;
    const chunk = d.chunk as string | undefined;
    if (!runId || !chunk) return;
    qc.setQueryData(["run", runId], (prev: unknown) =>
      prev
        ? {
            ...(prev as { transcript?: string[] }),
            transcript: [...((prev as { transcript?: string[] }).transcript ?? []), chunk],
          }
        : prev,
    );
  },
  // A structured card the agent chose to show instead of only prose --
  // see backend/src/oc8/agent/control_tools.py's render_component and
  // backend/src/oc8/agent/components.py's catalogue. Appended, same as
  // run.output_delta, and for the same reason: nothing here is replayed
  // from history on a fresh page load.
  "run.component_rendered": (qc, d) => {
    const runId = d.run_id as string | undefined;
    const componentKey = d.component_key as string | undefined;
    const props = d.props as Record<string, unknown> | undefined;
    if (!runId || !componentKey || !props) return;
    qc.setQueryData(["run", runId], (prev: unknown) =>
      prev
        ? {
            ...(prev as { components?: RunComponentDTO[] }),
            components: [
              ...((prev as { components?: RunComponentDTO[] }).components ?? []),
              { componentKey, props },
            ],
          }
        : prev,
    );
  },
  // One tool call the in-process (or isolated-container) engine just
  // executed -- see backend/src/oc8/realtime/emit.py's publish_run_tool_call
  // and its call site in agent/engine.py's step loop. Appended, same as
  // run.output_delta/run.component_rendered: the backend already persisted
  // this same entry via oc8.runtime.run_context.append_tool_call before
  // publishing, so a fresh page load sees it from the initial GET /runs/{id}
  // fetch too -- this event only spares an ALREADY-OPEN tab the wait for a
  // refetch, the same "spare a wait, not the only path to the data" role
  // run.status plays next to a plain poll.
  "run.tool_call": (qc, d) => {
    const runId = d.run_id as string | undefined;
    const call = d.call as Record<string, unknown> | undefined;
    if (!runId || !call) return;
    qc.setQueryData(["run", runId], (prev: unknown) =>
      prev
        ? {
            ...(prev as { toolCalls?: Record<string, unknown>[] }),
            toolCalls: [
              ...((prev as { toolCalls?: Record<string, unknown>[] }).toolCalls ?? []),
              call,
            ],
          }
        : prev,
    );
  },
  // One finished step's latency record (oc8.runtime.step_record), published
  // by both runtimes as the NEXT step starts -- see
  // backend/src/oc8/realtime/emit.py's publish_run_step_timing. Appended,
  // same as run.tool_call above and for the same reason: the backend already
  // persisted this entry to context->'stepTimings' before publishing, so a
  // fresh page load gets it from the initial GET too; this only spares an
  // already-open timeline the wait for a refetch before it can show that
  // step's duration.
  "run.step_timing": (qc, d) => {
    const runId = d.run_id as string | undefined;
    const timing = d.timing as Record<string, unknown> | undefined;
    if (!runId || !timing) return;
    qc.setQueryData(["run", runId], (prev: unknown) =>
      prev
        ? {
            ...(prev as { stepTimings?: Record<string, unknown>[] }),
            stepTimings: [
              ...((prev as { stepTimings?: Record<string, unknown>[] }).stepTimings ?? []),
              timing,
            ],
          }
        : prev,
    );
  },
  // One text fragment of the model's own answer as it streams in (Stage 2
  // token streaming) -- see backend/src/oc8/realtime/emit.py's
  // publish_run_token_delta, called from BOTH engines' streaming accumulator
  // callback (agent/engine.py's _live_token_delta and api/v1/internal_agent.
  // py's /step). Concatenated, not appended as a separate array element like
  // run.output_delta's stdout lines -- these fragments are words/tokens of
  // one continuous answer, not lines of a log. Each fragment carries its
  // step: the text of the next step (after a tool call) is a new paragraph.
  "run.token_delta": (qc, d) => {
    const runId = d.run_id as string | undefined;
    const text = d.text as string | undefined;
    if (!runId || !text) return;
    const step = typeof d.step === "number" ? d.step : null;
    const last = qc.getQueryData<number>(runLiveAnswerStepKey(runId));
    const newStep = step !== null && last !== undefined && step !== last;
    if (step !== null) qc.setQueryData(runLiveAnswerStepKey(runId), step);
    qc.setQueryData<string>(runLiveAnswerKey(runId), (prev) =>
      appendAnswer(prev ?? "", text, newStep),
    );
    qc.setQueryData(["run", runId], (prev: unknown) =>
      prev
        ? {
            ...(prev as { liveAnswer?: string }),
            liveAnswer: appendAnswer(
              (prev as { liveAnswer?: string }).liveAnswer ?? "",
              text,
              newStep,
            ),
          }
        : prev,
    );
  },
  // One fragment of the model's reasoning for step `step`, as it streams in
  // -- see backend/src/oc8/realtime/emit.py's publish_run_reasoning_delta.
  // Concatenated like run.token_delta, but per step: a fragment for a new
  // step starts the text over, since the finished step's reasoning already
  // lands on its stepTimings entry (run.step_timing).
  "run.reasoning_delta": (qc, d) => {
    const runId = d.run_id as string | undefined;
    const text = d.text as string | undefined;
    const step = typeof d.step === "number" ? d.step : 0;
    if (!runId || !text) return;
    qc.setQueryData(["run", runId], (prev: unknown) => {
      if (!prev) return prev;
      const current = (prev as { liveReasoning?: { step: number; text: string } }).liveReasoning;
      const base = current && current.step === step ? current.text : "";
      return { ...(prev as object), liveReasoning: { step, text: base + text } };
    });
  },
  // The agent's whole to-do list as of the last todo_write call (whole-list
  // replace, not appended like toolCalls/components above) -- see
  // backend/src/oc8/agent/control_tools.py's ControlOutcome.todos and its
  // publish call sites in engine.py/internal_agent.py.
  "run.todos_updated": (qc, d) => {
    const runId = d.run_id as string | undefined;
    const todos = d.todos as unknown[] | undefined;
    if (!runId || !todos) return;
    qc.setQueryData(["run", runId], (prev: unknown) =>
      prev ? { ...(prev as object), todos } : prev,
    );
  },
  // A message written to a running run was read at step N (backend
  // runtime/run_inputs.py publish_inputs_consumed).
  "run.input_consumed": (qc, d) => {
    const runId = d.run_id as string | undefined;
    if (runId) qc.invalidateQueries({ queryKey: ["run-steering", runId] });
  },
  "agent.status": (qc, d) => {
    const agentId = d.agent_id as string | undefined;
    const status = d.status as string | undefined;
    if (!agentId || !status) return;
    qc.setQueryData(["agents"], (prev: Agent[] | undefined) =>
      prev?.map((a) => (a.id === agentId ? { ...a, status: mapAgentStatus(status) } : a)),
    );
    qc.invalidateQueries({ queryKey: ["agents", agentId] });
    // What makes the status bar say "läuft" brings the run onto the Live tab
    // too: the timeline is refetched (throttled, see refetchLiveSoon), and a run
    // started meanwhile (webhook, schedule) appears without a reload.
    refetchLiveSoon(qc, agentId);
  },
  "activity.logged": (qc) => {
    // Invalidate rather than prepend: the feed is now keyed by (agent, limit)
    // and paged on the server, so patching one cache entry by hand would leave
    // the others stale and could duplicate a row the next page also returns.
    qc.invalidateQueries({ queryKey: ["activity"] });
  },
  // Each of them for a person's own cards of Oscar too (`direct-access`), which
  // no other list holds.
  "approval.created": (qc) => {
    qc.invalidateQueries({ queryKey: ["approvals", "pending"] });
    qc.invalidateQueries({ queryKey: ["direct-access"] });
  },
  "approval.decided": (qc) => {
    qc.invalidateQueries({ queryKey: ["approvals"] });
    qc.invalidateQueries({ queryKey: ["direct-access"] });
  },
  // A pending card's content changed (its file preview arrived). Ids only.
  "approval.updated": (qc) => {
    qc.invalidateQueries({ queryKey: ["approvals"] });
    qc.invalidateQueries({ queryKey: ["direct-access"] });
  },
  "handoff.status": (qc) => qc.invalidateQueries({ queryKey: ["handoffs"] }),
  "flow_run.status": (qc) => {
    qc.invalidateQueries({ queryKey: ["flow-runs"] });
    qc.invalidateQueries({ queryKey: ["flow-run"] });
  },
  "supervision.intervention": (qc) =>
    qc.invalidateQueries({ queryKey: ["supervision-interventions"] }),
  // One step of a "Test connection" run (spawn/handshake/list_tools/result)
  // -- see backend/src/oc8/realtime/emit.py's publish_mcp_test_log. Appended,
  // same shape as run.output_delta: nothing here is replayed from history,
  // so a drawer opened after the test finished only shows what arrives on
  // the NEXT test run.
  "mcp.test.log": (qc, d) => {
    const connectionId = d.connection_id as string | undefined;
    const step = d.step as string | undefined;
    const message = d.message as string | undefined;
    if (!connectionId || !step || !message) return;
    qc.setQueryData(mcpTestLogKey(connectionId), (prev: McpTestLogLine[] | undefined) => [
      ...(prev ?? []),
      { step, message },
    ]);
  },
  // A notification row was created for this member (backend publishes only
  // {kind}): refetch the bell's count and list.
  "notification.created": (qc) => qc.invalidateQueries({ queryKey: notificationKeys.all }),
  // A rehearsal suite changed state (backend agent_tests): refetch the Tests
  // tab, that suite's detail and the versions list (its testSummary column).
  "agent_test.suite": (qc, d) => {
    const agentId = d.agent_id as string | undefined;
    if (!agentId) return;
    qc.invalidateQueries({ queryKey: ["agents", agentId, "tests"] });
    const suiteId = d.suite_id as string | undefined;
    if (suiteId) qc.invalidateQueries({ queryKey: ["agents", agentId, "test-suites", suiteId] });
    qc.invalidateQueries({ queryKey: ["agents", agentId, "versions"] });
  },
  // A batch run changed status or progress (backend batches/driver): refetch
  // the Batch tab's list and that batch's detail; its rows ride on the detail key.
  "agent_batch.changed": (qc, d) => {
    const agentId = d.agent_id as string | undefined;
    if (!agentId) return;
    qc.invalidateQueries({ queryKey: ["agents", agentId, "batches"], exact: true });
    const batchId = d.batch_id as string | undefined;
    if (batchId) qc.invalidateQueries({ queryKey: ["agents", agentId, "batches", batchId] });
  },
  // An agent's rule suggestions changed (backend learning/rule_suggestions:
  // found, refreshed, accepted, declined; ids only): refetch the banner
  // under "Was darf er?", the rules (another editor's accept added one)
  // and the approvals, whose cards carry one.
  "agent.rule_suggestion": (qc, d) => {
    const agentId = d.agent_id as string | undefined;
    if (!agentId) return;
    qc.invalidateQueries({ queryKey: ["agents", agentId, "rule-suggestions"] });
    qc.invalidateQueries({ queryKey: ["agents", agentId, "guardrails"] });
    qc.invalidateQueries({ queryKey: ["approvals"] });
  },
  "copilot.profile": (qc) => qc.invalidateQueries({ queryKey: ["copilot", "profile"] }),
  "copilot.responsibility": (qc) => {
    qc.invalidateQueries({ queryKey: ["copilot", "responsibilities"] });
    qc.invalidateQueries({ queryKey: ["copilot", "profile"] });
  },
  "copilot.followup": (qc) => qc.invalidateQueries({ queryKey: ["copilot", "followups"] }),
  // A builder proposal's status changed (published after the commit). Ids
  // only, to the requester: refetch the card.
  "copilot.agent_builder": (qc, d) => {
    const proposalId = d.proposal_id as string | undefined;
    if (!proposalId) return;
    qc.invalidateQueries({ queryKey: ["copilot", "builder", proposalId] });
  },
  // A solution proposal was applied, refused or replaced (after the
  // commit). Ids only, to its owner: refetch the card.
  "copilot.solution": (qc, d) => {
    const proposalId = d.proposal_id as string | undefined;
    if (!proposalId) return;
    qc.invalidateQueries({ queryKey: ["copilot", "solution", proposalId] });
  },
  // A new turn in a chat this browser's member may open (backend
  // realtime/emit.py publish_chat_message_created). Ids only, delivered per
  // member: refetch rather than patch, so the message arrives with its
  // attachments and author resolved exactly as GET returns them.
  "chat.message_created": (qc, d) => {
    const sessionId = d.session_id as string | undefined;
    if (!sessionId) return;
    qc.invalidateQueries({ queryKey: ["chat", "messages", sessionId] });
    qc.invalidateQueries({ queryKey: ["chat", "session", sessionId] });
    qc.invalidateQueries({ queryKey: ["chat", "sessions"] });
  },
  // A chat's own fields changed -- its title, generated after the first
  // message or renamed in another tab (backend realtime/emit.py
  // publish_chat_session_updated). Ids only: refetch the lists and the chat,
  // not its transcript, which did not change.
  "chat.session_updated": (qc, d) => {
    const sessionId = d.session_id as string | undefined;
    if (!sessionId) return;
    qc.invalidateQueries({ queryKey: ["chat", "session", sessionId] });
    qc.invalidateQueries({ queryKey: ["chat", "sessions"] });
  },
};

// backend agent.status -> mock UI AgentStatus (running|warning|error|paused|waiting_for_task)
// Handles BOTH vocabularies: the WS "agent.status" event carries the raw
// backend column ("idle", "waiting_for_approval", ...), while the REST
// agent endpoints already pre-map through AGENT_STATUS_TO_UI
// (backend/src/oc8/api/v1/_serializers.py) and send "waiting_for_task"
// directly -- so an already-mapped value must pass through unchanged
// rather than fall into the "anything else" bucket below.
function mapAgentStatus(s: string): Agent["status"] {
  if (s === "running") return "running";
  if (s === "error") return "error";
  if (s === "idle" || s === "waiting_for_task") return "waiting_for_task";
  if (s === "paused" || s === "waiting_for_approval" || s === "pending_approval") return "paused";
  // stopped | anything else -> not a UI alert; keep as paused-ish "idle" look
  return "paused";
}

function mapActivityStatus(s: string): ActivityItem["status"] {
  if (s === "success" || s === "warning" || s === "error" || s === "info") {
    return s;
  }
  return "info";
}

export function applyEvent(qc: QueryClient, e: RealtimeEvent): void {
  patchers[e.type]?.(qc, e.data);
}

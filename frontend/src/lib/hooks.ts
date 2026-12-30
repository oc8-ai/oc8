// TanStack Query hooks over the oc8 control-plane API. Return shapes match the
// existing TypeScript interfaces so screens swap mock imports for these hooks.

import { withConfirmedNames } from "@/lib/confirmed-names";
import { errorCode } from "@/lib/hire-error";
import type {
  ConnectionRequiredInfo,
  LoginFieldChoices,
  ToolDeniedInfo,
  ToolNoticeInfo,
} from "@/lib/connections";
import type { BuilderOwnActionDTO, BuilderRuleDTO } from "@/lib/agent-builder-api";
import {
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
  type InfiniteData,
  type QueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { syncInFlight } from "@/lib/sync-status";
import {
  api,
  ApiError,
  deleteFile,
  retryUnlessRefused,
  fetchCapaIcon,
  listInstructionFiles,
  previewBackup,
  previewCapaExport,
  restoreBackup,
  uploadInstructionFile,
  type CapaExportItemInput,
  type FileAttachmentDTO,
} from "@/lib/api";
import type { RuntimeOption } from "@/components/runtime-picker";
import type { GuardrailLibraryEntry, GuardrailPreset } from "@/components/guardrail-preset-picker";
import {
  mcpTestLogKey,
  runLiveStateKey,
  type McpTestLogLine,
  type RunLiveState,
} from "@/lib/live/apply-event";
import type {
  ActivityItem,
  Agent,
  DataSource,
  Department,
  Integration,
  KbChunk,
  KnowledgeBase,
  KnowledgeDocument,
  SimilarChunk,
  SourceAccessHint,
  Task,
} from "@/lib/mock-data";
import type { RuleSuggestion } from "@/lib/guardrails-api";
import { CREATE_TRIGGER } from "@/lib/schedule-work";
import type { Skill } from "@/lib/skills";
import type { ChangeLineDTO } from "@/lib/change-lines";
import type { QuestionAnswers, QuestionDTO } from "@/lib/conversation-api";
import { useLang } from "@/lib/i18n";
import {
  localizeActivity,
  localizeAgent,
  localizeDepartment,
  localizeKnowledgeBase,
  localizeLabeled,
  localizeSkill,
  localizeTask,
} from "@/lib/localize-demo";

export interface ToolPolicy {
  enabled: boolean;
  read: boolean;
  modify: boolean;
  approvalEur: number | null;
  approvalActions: string[];
  only: string[] | null;
  connectionId?: string | null;
  // Generic "with limits" rules -- see `Condition`
  // (@/components/guardrail-preset-picker). Mirrors `ToolPolicyDTO.conditions`.
  conditions?: import("@/components/guardrail-preset-picker").Condition[];
  // Usage limits -- see `UsageLimit`. Mirrors `ToolPolicyDTO.limits`.
  limits?: import("@/components/guardrail-preset-picker").UsageLimit[];
}

export interface AgentDetail extends Agent {
  mission: string;
  departmentName: string | null;
  effectiveTools: Record<string, ToolPolicy>;
  departmentFrameTools: Record<string, ToolPolicy>;
  missionTranslations?: Record<string, string>;
  /** The published version a run executes; v1 from the hire on. */
  currentVersionNo?: number | null;
  /** Hired, but the hire awaits its approval: nothing is published on top. */
  awaitingHireApproval?: boolean;
}

export interface ApprovalOption {
  key: string;
  label: string;
  detail: string;
}

/** What a Copilot direct-access approval is about (copilot direct access §8). */
export interface DirectAccessInfo {
  sessionId: string;
  toolKey: string;
  label: string;
  memberName: string;
  account: "own" | "organisation" | null;
  /** "member": the person decides; "department": its own policy holds the call. */
  decider: "member" | "department";
  grantId: string | null;
  grantActive: boolean;
  /** The person approved; the department whose policy holds the write still has to. */
  awaitingDepartment?: boolean;
  /** Existing agents that fit the request, best first; empty or absent when none. */
  agents?: { id: string; name: string; department: string; score: number }[];
  /** The name of the login the direct path would use. */
  loginName?: string;
  /** After how many hours a yes to this offer ends by itself; null: with its chat. */
  grantHours?: number | null;
  /** The person's own message that an agent would be handed. */
  request?: string;
  /** Set once the person chose an agent: the run it started. */
  chosenAgent?: { id: string; name: string; runId: string } | null;
}

export interface Approval {
  id: string;
  // `null` for a card no agent raised: a flow stage's question
  // (`actionType` "flow_approval").
  agentId: string | null;
  title: string;
  detail: string;
  amount: string | null;
  time: string;
  status: string;
  // "decision" approvals were raised by an agent that hit something it may not
  // decide alone; they carry the alternatives it proposed. Everything else is a
  // plain yes/no on an action it is holding.
  actionType?: string;
  options?: ApprovalOption[];
  recommendation?: string | null;
  decisionOption?: string | null;
  // Only meaningful on a decision response: whether the suspended run was
  // actually resumed. False means the decision was recorded but the held action
  // never ran (no run left to resume), which the operator must be told rather
  // than shown a bare "Approved". Null when the decision had no run to resume
  // (a flow's approval stage, a memory write, ...).
  resumed?: boolean | null;
  // A comment of the reader's takes the account of the person the work is for
  // away from it: with either decision, or only when they reject.
  commentEndsAccount?: "any" | "reject" | null;

  // ---- department-scoped workspace (§5, additive) ----
  // `null` means TENANT-WIDE, which today is only the budget incident and is
  // shown only to somebody unrestricted. Do not treat it as "unknown".
  departmentId?: string | null;
  departmentName?: string;
  agentName?: string;
  taskId?: string | null;
  taskTitle?: string;
  // The run this approval is holding, when there is one (resolved backend-side
  // from the approval's task -- ApprovalRequest has no run column). `null`/absent
  // for an approval that blocks no run, which is what the needs-me queue sorts
  // on: work parked mid-task outranks a standalone question.
  runId?: string | null;
  // ISO-8601. `time` above is NOT this: it comes from payload["time"], which
  // only the demo seed writes, so it is "" on every real row. Age on a row has
  // to be computed from `createdAt` or it says nothing.
  createdAt?: string;
  decidedByName?: string;
  // What is actually being held. The whole reason the detail pane exists.
  toolName?: string | null;
  toolArguments?: Record<string, unknown>;
  // What the approver changed before approving (only a message's text); empty
  // or absent when the call ran as held.
  editedArguments?: Record<string, unknown>;
  titleTranslations?: Record<string, string>;
  detailTranslations?: Record<string, string>;
  // Structured "why" behind a PDP-raised approval -- `ApprovalDTO.reasonContext`
  // verbatim: `{code: "condition_matched" | "always_requires_approval" |
  // "value_threshold_exceeded", ...}`. `null`/absent for approvals not raised
  // via `authorize_tool_call` (e.g. agent decision requests) -- `detail`
  // remains the only "why" for those.
  reasonContext?: Record<string, unknown> | null;
  // The person's "Always allow" rule left this card to them: the call repeats.
  ruleLimitReached?: boolean;
  recordUrl?: string | null;
  // Other records the held call names (a customer, a product), and once it
  // ran, the record it created. Both already pass the server's safe-URL check.
  relatedLinks?: { label: string; url: string }[];
  resultUrl?: string | null;
  // Approved, but not carried out: its system was renamed or removed since.
  systemChanged?: boolean;
  // The builder proposal a "copilot.agent_builder" approval decides (the pane
  // shows the same preview read-only). null/absent for every other kind.
  proposalId?: string | null;
  // A Copilot direct-access offer or held write; null/absent for every other kind.
  directAccess?: DirectAccessInfo | null;
  // The person's own pending write-tier card: it may offer "Always allow for me".
  alwaysAllowOffered?: boolean;
  // What the card says is not for this reader: title, detail, options and the
  // rest are empty. Who asks, where and since when stay.
  contentHidden?: boolean;
  // `contentHidden`, and the reader decides it all the same: a part of it is
  // meant for another person alone, or `hiddenBecause` says why.
  partWithheld?: boolean;
  // "blocked": an administrator blocks a system it was worded from. Nobody reads
  // it for now, and who decides it can only reject it.
  hiddenBecause?: "blocked" | null;
  // "Immer erlauben" adds a visible rule to the agent (the caller may edit
  // it, and a plain hold raised the card); false: a personal approval only.
  alwaysAllowAsRule?: boolean;
  // On a decision with "Immer erlauben" that added the agent's rule: true
  // while it waits in the working copy for "publish this version".
  rulePending?: boolean | null;
  // What a held web call is about: a host ("example.com") or "search:web".
  // The "always allow" offer then covers only that.
  scope?: string | null;
  // Every file a held upload sends, in order, unresolved references
  // included, and where they go (from the call's other arguments).
  heldFiles?: HeldFile[];
  heldTarget?: string;
  // The open rule suggestion this card's approvals reached (pending or
  // decided), for a caller who may edit the agent; only the list
  // (`GET /approvals`) carries it. Never applied by deciding the card.
  ruleSuggestion?: RuleSuggestion | null;
}

export interface HeldFile {
  // False for a reference that names no file of the run: only `reference`.
  resolved: boolean;
  fileId: string | null;
  reference: string;
  name: string;
  size: number;
  mimeType: string;
  // Page images oc8 rendered (ids for GET /files/{id}/preview). null while
  // the render runs; empty when there is none (`previewNote` says why).
  previews: string[] | null;
  previewNote: string | null;
}

/** A question an agent parked mid-run. The other half of the workspace queue. */
export interface Clarification {
  id: string;
  runId: string;
  agentId: string;
  agentName: string;
  departmentId: string;
  departmentName: string;
  question: string;
  status: string;
  createdAt: string;
  /** The structured questions behind `question`; empty for a plain one. */
  questions?: QuestionDTO[];
  /** Where the asking run comes from, e.g. "Batch 'Leads Q1', row 37". */
  contextLabel?: string | null;
  /** An answer in the reader's own words takes the account of the person the
   *  run is for away from it; an offered option does not. */
  wordsEndAccount?: boolean;
  /** `question`, `questions` and `contextLabel` left out: the reader may
   *  neither see them nor answer. */
  contentHidden?: boolean;
  /** This reader answers it in the queue: also one asked of them alone, by an
   *  agent of a department they have no seat in. */
  mayAnswer: boolean;
}

/** One card on the My Work task board -- across every department the caller
 * can see, unlike the department detail page's board which is scoped to one. */
export interface TaskBoardRow {
  id: string;
  title: string;
  state: string;
  column: "backlog" | "in_progress" | "waiting" | "done";
  departmentId: string;
  departmentName: string;
  agentId: string | null;
  agentName: string | null;
  requestedByMemberId: string | null;
  parentTaskId: string | null;
  delegationDepth: number;
  createdAt: string;
  /** The title is not for this reader, and is left out. */
  contentHidden?: boolean;
}

export interface ClarificationAnswer {
  id: string;
  runId: string;
  status: string;
  answer?: string | null;
}

/** One person standing in one department. */
export interface Seat {
  departmentId: string;
  departmentName: string;
  seatRole: string; // dept_viewer | dept_approver
  /** WRITE authority over Agent, in THIS department only. Independent of
   *  `seatRole` — a dept_viewer may hold it, a dept_approver may not — and
   *  never folded into a permission string: it never appears in
   *  `callerPermissions`. See `useMayManageAgent` (governance-hooks.ts). */
  agentManage: boolean;
  /** Manage the flows THIS department owns, and their triggers -- the flow
   *  twin of `agentManage`, likewise never in `callerPermissions`. */
  flowManage?: boolean;
  /** What this seat carries beyond its `seatRole`, in THIS department only:
   *  the owner's seat in their personal department lists the run, version,
   *  trigger and skill permissions it holds there; every other seat lists
   *  nothing. Never in `callerPermissions`. See `useMayInDepartment`. */
  ownerPermissions?: string[];
}

export interface McpConnection {
  id: string;
  name: string;
  transport: string;
  serverUrl: string;
  command: string;
  args: string[];
  departmentId: string | null;
  // In no department, and so reaching no agent's run until it gets one (the
  // MCP gateway hands a run only its own department's connections). False for
  // an integration or an organisation login, which reach agents unbound.
  needsDepartment?: boolean;
  connected: boolean;
  scopes: string[];
  health: Record<string, unknown>;
  // Presets the connection's plugin ships, resolved server-side from its
  // manifest -- empty for a plugin that ships none. See
  // `@/components/guardrail-preset-picker` for how these become a policy.
  guardrailPresets: GuardrailPreset[];
  // The connection's plugin's own `guardrails/*.toml` library (design §3-6),
  // resolved server-side exactly as `guardrailPresets` is -- `null` for a
  // plugin that ships no such folder (the common case today) or is no longer
  // installed, never an empty array standing in for "none". When present,
  // `GuardrailPresetPicker` replaces the generic `guardrailPresets` list
  // with this one grouped by `useCase` -- see that component.
  guardrailLibrary: GuardrailLibraryEntry[] | null;
  // Whether the manifest connection declares a `value_spec`, i.e. whether
  // an approval-euro threshold can ever affect a decision for this
  // connection.
  hasValueSpec: boolean;
  // The tools that reach people outside (the connection's `outward_tools`
  // seam). Even an autonomous agent asks before these unless it was granted
  // the outward tier. Optional so fixtures that predate it read as none.
  outwardTools?: string[];
  // The plugin this connection was set up from (matched server-side via the
  // config["_plugin_name"] stamp `CapaSetupDialog`'s flow writes) -- null
  // for a connection created by hand via "Add connection", never through a
  // Capa's setup flow. Lets the Capas page fold a connection's live status
  // into its owning Capa's own card instead of listing it separately.
  pluginName: string | null;
  // Which credential_types/*.toml entry a login for this connection must be
  // (the manifest's ToolPackConnection.credential_type, resolved server-side
  // exactly like guardrailPresets) -- null for a connection whose plugin
  // doesn't declare one yet or is no longer installed. Lets a "New login"
  // flow skip asking the operator to pick a credential type from every
  // registered one, most of which are irrelevant to this tool.
  credentialType: string | null;
  // Which attributes a Conditions editor may build a "with limits" rule
  // against for this connection -- mirrors `GuardrailAttributeDTO`
  // (backend/src/oc8/schemas/dto.py), CAPA-declared per connection/tool-action
  // (`ToolPackConnection.guardrail_attributes`, capas/manifest.py). The
  // editor must never offer an attribute absent here: this list IS the
  // "technically available and evaluable" boundary the generic Condition
  // model (design correction #2) requires.
  guardrailAttributes: GuardrailAttribute[];
}

export interface GuardrailAttribute {
  key: string;
  label: string;
  labelTranslations: Record<string, string>;
  datatype: "number" | "string" | "boolean" | "enum";
  enumValues: string[];
  // Scopes this attribute to specific tool names; empty means every tool on
  // this connection may expose it.
  tools: string[];
}

// Model config DTO (§ model registry). Provider/locality are free-form
// strings backed by the registry, not the mock catalog's fixed union — the
// `model` field is the free-text provider tag (e.g. "llama3.1:8b").
export interface ModelDTO {
  id: string;
  provider: string;
  name: string;
  status: string;
  costTier: string;
  latency: string;
  assignedTo: string[];
  note: string;
  model: string;
  locality: "cloud" | "local";
  displayName: string | null;
  // The completion budget resolve_params falls back to for any agent on this
  // model that sets no per-agent override. null means "server default"
  // (OC8_DEFAULT_MAX_TOKENS, 4096 unless set), not "unlimited".
  maxTokens?: number | null;
  // Free-form reasoning-effort knob forwarded verbatim to providers that
  // support it (e.g. Anthropic). Not validated against a fixed set of
  // values -- the provider owns what it accepts and that changes on its
  // own schedule. null means "not set".
  effort?: string | null;
  // Free-form top-level request fields forwarded verbatim after every named
  // field (e.g. OpenRouter's `provider`/`top_p`) -- oc8 has no schema for
  // these, the provider does. null/undefined means "none set".
  extra?: Record<string, unknown> | null;
  usedByCopilot: boolean;
  /** Whether this is the organisation's decision model (oc8.decide). Absent
   *  on an older backend. */
  usedForDecisions?: boolean;
  /** What the model is for (spec 2026-11-27 §9). A speech or decision model
   *  is never offered to chats (`chatEnabled` false). Absent on an older
   *  backend: chat. */
  capability?: ModelCapability;
  // Whether members may pick this model in a chat. Absent on an older
  // backend, where every model was pickable.
  chatEnabled?: boolean;
  supportsVision?: boolean;
  /** Whether this model can think; the chat shows its reasoning-level control
   *  only then. Absent on an older backend. */
  supportsReasoning?: boolean;
  credentialId: string | null;
  healthError: string | null;
  healthCheckedAt: string | null;
  /** Auto-router (`provider="auto"`): tier → concrete ModelConfig id. */
  autoTiers?: Record<string, string> | null;
  autoShadowOnly?: boolean;
  autoDecisionShadow?: boolean;
  autoCascadeVerify?: boolean;
  autoPreferenceRouter?: boolean;
  autoPreferenceExamples?: Array<Record<string, unknown>> | null;
}

export type ModelCapability = "chat" | "speech_to_text" | "text_to_speech" | "decision";

export interface ModelProviderDTO {
  canonical: string;
  locality: string;
  available: boolean;
  /** Set up by this tenant (its own key, or a platform key). Ollama and the
   * ChatGPT subscription are always `available` but only `connected` once
   * the tenant has a key for them. */
  connected?: boolean;
  /** Optional display label (e.g. Auto's "Auto (complexity router)"). */
  label?: string;
  /** A decision provider (oc8.decide): its models answer typed questions
   * and never chat; they carry the "decision" capability. */
  decision?: boolean;
  /** A decision provider that runs on the tenant's own server. */
  selfHosted?: boolean;
}

export interface OrganizationSettingsDTO {
  id: string;
  name: string;
  slug: string;
  tier: string;
  region: string;
  // Deliberately snake_case, unlike every field above it: settings.py's
  // `OrganizationSettings`/`OrganizationSettingsUpdate` are plain pydantic
  // BaseModel, not this codebase's CamelModel, so the wire key really is
  // `active_smtp_credential_id` -- sending `activeSmtpCredentialId` would be
  // silently dropped (unknown key) rather than rejected. `null`/omitted from
  // GET means no mail server is configured (task-8-brief.md). Optional here
  // (not on every other field) only so existing fixtures that predate this
  // task (e.g. backup-panel.test.tsx's ORG) don't have to be touched.
  active_smtp_credential_id?: string | null;
  /** IANA zone new agent schedules are read in (also on /me). */
  timezone?: string;
}

export interface ModelWriteBody {
  provider: string;
  model: string;
  locality: string;
  displayName?: string;
  maxTokens?: number;
  effort?: string;
  extra?: Record<string, unknown>;
  usedByCopilot?: boolean;
  /** Decision models only: make this the organisation's decision model
   * (true) or stop using it (false). Left out, nothing changes. */
  usedForDecisions?: boolean;
  chatEnabled?: boolean;
  /** Left out on an update, the stored capability is kept. */
  capability?: ModelCapability;
  supportsVision?: boolean;
  supportsReasoning?: boolean;
  credentialId?: string | null;
  autoTiers?: Record<string, string> | null;
  autoShadowOnly?: boolean;
  autoDecisionShadow?: boolean;
  autoCascadeVerify?: boolean;
  autoPreferenceRouter?: boolean;
  autoPreferenceExamples?: Array<Record<string, unknown>> | null;
}

export interface RunComponentDTO {
  componentKey: string;
  props: Record<string, unknown>;
}

export interface RunTodoDTO {
  content: string;
  status: "pending" | "in_progress" | "completed";
}

export interface LiveReasoning {
  step: number;
  text: string;
}

/** `/runs/{id}/cancel` or `/runs/{id}/stop`: who may use which differs. */
export type RunStopDoor = "cancel" | "stop";

export interface RunDTO {
  id: string;
  agentId: string;
  state: string; // queued | running | waiting_for_input | waiting_for_approval | done | failed
  /** Of a run started from the company overview: what the agent got of the
   *  thing when it began to work. "nothing": it, or whoever started the run,
   *  may not see it, or it is gone. null: not begun, or another run. */
  thing?: "given" | "nothing" | "not_read" | null;
  /** A stop asked of it while it still runs ("Wird gestoppt …"): when, from
   *  the server's record, so a reload or another viewer sees it too. */
  stopRequestedAt?: string | null;
  forceRequested?: boolean;
  question?: string;
  phase?: string | null;
  output?: string | null;
  // Why a failed run failed, in words an operator can act on (the runtime's
  // own sentence, or the error that stopped it). Null for every other state.
  failureReason?: string | null;
  // A tool call needed an account that is not connected (connections): the
  // chat and the run detail show a "connect" call to action for it.
  connectionRequired?: ConnectionRequiredInfo | null;
  // Tools the run could not offer for an admin's configuration error (an
  // incomplete or ambiguous login): a quiet line each, not a call to action.
  toolNotices?: ToolNoticeInfo[];
  // A tool call the department frame (or the agent's own guardrails)
  // withholds: the run detail and the chat say which and where it is allowed.
  toolDenied?: ToolDeniedInfo | null;
  // Data rights blocked a tool call, and there is no login to connect for it.
  accessRefused?: boolean;
  // An approved call was not made: its system was renamed or removed since.
  // Only for a reader who may see the card.
  systemChanged?: boolean;
  // The reader may not see what the run read: its content is left out, its
  // state, times and token counts are not.
  contentHidden?: boolean;
  // What this reader may do with it, as the server decides: answer what it
  // asks, and the route that stops it for them (null: none). Filled where one
  // run is read and for what Oscar delegated.
  mayAnswer?: boolean;
  stopVia?: RunStopDoor | null;
  // The run asks as this reader: a login they connect is the one it misses.
  loginIsYours?: boolean;
  steps: number;
  toolCalls: Array<Record<string, unknown>>;
  taskId?: string | null;
  // From the agent's most recent todo_write call (whole-list-replace, not an
  // append log — same durability as toolCalls/steps, present from the initial
  // GET /runs/{id} fetch, no WS-live patcher exists for it yet).
  todos?: RunTodoDTO[];
  // One entry per model step, in step order: {step, modelWaitMs, ttftMs,
  // toolWaitMs, stepWallMs}, plus {tokensIn, tokensOut, reasoningTokens,
  // maxTokens, reasoning} where the step recorded them. From GET /runs/{id}, and kept current by the
  // "run.step_timing" patcher (lib/live/apply-event.ts) as each step ends.
  // Typed loosely on purpose, exactly like toolCalls above: this is a
  // pass-through of a JSONB list, and lib/run-steps.ts is the one place that
  // reads a key out of it.
  stepTimings?: Array<Record<string, unknown>>;
  // Never returned by the backend -- populated client-side only, by the
  // "run.output_delta" live-event patcher (lib/live/apply-event.ts) as chunks
  // arrive over the WS. Absent until the first delta lands, so a fresh
  // GET /runs/{id} (e.g. on navigation) starts a run with no transcript yet.
  transcript?: string[];
  // Same shape as transcript above: never returned by GET /runs/{id}, filled
  // in only by the "run.component_rendered" live-event patcher as the agent
  // calls render_component during the run.
  components?: RunComponentDTO[];
  // The model's own answer as it streams in (Stage 2 token streaming),
  // filled in by the "run.token_delta" patcher. Unlike `transcript` above
  // (an ARRAY of separate stdout lines, container runtimes only) this is
  // ONE concatenated string -- token fragments are meant to run together
  // into flowing prose, not sit on their own lines -- and it applies to
  // every runtime, in-process or isolated. Same "never from GET, WS-only"
  // rule: absent until the first fragment lands.
  liveAnswer?: string;
  // The model's reasoning for the step in progress, filled in by the
  // "run.reasoning_delta" patcher and reset when a new step starts. Same
  // "never from GET, WS-only" rule as liveAnswer: a finished step's reasoning
  // is on its stepTimings entry instead.
  liveReasoning?: LiveReasoning;
  // The version this run is pinned to, by NUMBER -- what the Versions tab shows
  // and what GET /agents/{id}/versions/{n} is addressed by. Null for a run
  // created before pinning existed: migration 0099 deliberately did not
  // backfill those, because inventing a version for a historical run is a claim
  // about the past nothing supports.
  agentVersionNo?: number | null;
  // AgentRun.updated_at -- the run's heartbeat (backend/src/oc8/runtime/reconcile.py's
  // HEARTBEAT_SECONDS/ABANDONED_AFTER). Only refreshed by the poll in useRun below:
  // the "run.status" WS event fires on state transitions, not on a plain heartbeat
  // tick, so a run sitting in "running" for minutes would otherwise show a stale
  // value from whenever the page last fetched.
  updatedAt: string;
}

export function isTerminalRunState(state: string): boolean {
  return state === "done" || state === "failed" || state === "interrupted";
}

// GET /runs/{id} never carries liveAnswer (it arrives only on run.token_delta).
// A poll that replaced the cache would wipe the text the model is still
// streaming. Keep the fragments already on screen.
//
// Nor can it be trusted on `state` once a "run.status" event has spoken: the
// executor publishes a transition before committing it, and an in-process run
// keeps its RUNNING transition uncommitted until it ends -- so the GET keeps
// reading "queued" for a run the header already shows as running. The event
// is the newer word, and wins.
export function mergePolledRun(
  previous: RunDTO | undefined,
  fresh: RunDTO,
  live?: RunLiveState,
): RunDTO {
  let merged = fresh;
  if (previous?.liveAnswer || previous?.liveReasoning) {
    merged = { ...merged, liveAnswer: previous.liveAnswer, liveReasoning: previous.liveReasoning };
  }
  if (live && live.state !== fresh.state) {
    merged = { ...merged, state: live.state, phase: live.phase ?? fresh.phase };
  }
  return merged;
}

const keys = {
  departments: ["departments"] as const,
  agents: ["agents"] as const,
  agent: (id: string) => ["agents", id] as const,
  board: (id: string) => ["departments", id, "board"] as const,
  models: ["models"] as const,
  integrations: ["integrations"] as const,
  skills: ["skills"] as const,
  bases: ["knowledge", "bases"] as const,
  sources: ["knowledge", "sources"] as const,
  activity: ["activity"] as const,
  approvals: (status: string) => ["approvals", status] as const,
  clarifications: ["clarifications"] as const,
  tasks: (departmentId?: string) => ["tasks", departmentId ?? "all"] as const,
  mcp: ["mcp", "connections"] as const,
};

// ---- Shared search/filter/group/pagination contract (Design System
// Consistency plan, spec §1.1) -- consumed by every hook below that reads a
// `Page[T]` envelope, and re-exported for `roles-hooks.ts`'s `useAssignees`
// so the query-building logic exists in exactly one place. ----

export interface ListQueryParams {
  search?: string;
  filters?: Record<string, string>;
  groupBy?: string | null;
  includeArchived?: boolean;
  page?: number; // 1-indexed
  pageSize?: number;
}

export interface Page<T> {
  items: T[];
  totalCount: number;
}

// The `groupBy` field's WIRE name is not uniform across the 7 backend
// list-query endpoints (Tasks 3-9): `/agents`, `/departments`, and `/members`
// declare it `Query(alias="groupBy")`, while `/skills`, `/knowledge/bases`,
// `/knowledge/sources`, and `/capas/available` accept it unaliased as
// `group_by` (backend/src/oc8/api/v1/{catalog,knowledge,capas}.py). Every
// other field (search/limit/offset) is spelled the same everywhere, so only
// this one key is a per-call-site parameter rather than a hardcoded default.
function toQueryString(params: ListQueryParams = {}, groupByKey = "groupBy"): string {
  const q = new URLSearchParams();
  if (params.search) q.set("search", params.search);
  for (const [k, v] of Object.entries(params.filters ?? {})) {
    if (v) q.set(k, v);
  }
  if (params.groupBy) q.set(groupByKey, params.groupBy);
  if (params.includeArchived) q.set("includeArchived", "true");
  const pageSize = params.pageSize ?? 20;
  q.set("limit", String(pageSize));
  q.set("offset", String(((params.page ?? 1) - 1) * pageSize));
  return q.toString();
}

export { toQueryString };

export const useDepartments = (params: ListQueryParams = {}) => {
  const { lang } = useLang();
  return useQuery({
    queryKey: [...keys.departments, params] as const,
    // `groupBy` alias -- `/departments` matches `/agents`/`/members`.
    queryFn: () => api.get<Page<Department>>(`/departments?${toQueryString(params)}`),
    select: (page) => ({
      ...page,
      items: page.items.map((d) => localizeDepartment(d, lang)),
    }),
  });
};

/** "dev" | "community" -- which login mode this instance runs. The user
 *  detail page reads this to decide whether to show password controls: they
 *  render only in "community" mode, this edition's one real login door.
 *  `demo` is true when `OC8_DEMO=true` (ACME showcase seed). `memberInvites`
 *  is "external" when the deployment invites people itself (a role, no
 *  password; it may refuse with its own message). */
export const useAuthConfig = () =>
  useQuery({
    queryKey: ["auth", "config"] as const,
    queryFn: () =>
      api.get<{
        mode: "dev" | "community";
        demo?: boolean;
        initialized?: boolean;
        memberInvites?: "local" | "external";
        /** The identity provider's self-service account page
         *  (`OC8_ACCOUNT_MANAGEMENT_URL`); `null` when not configured. */
        accountManagementUrl?: string | null;
        /** True when this instance keeps people signed in on a device; the
         *  profile's "Signed-in devices" panel shows only then. */
        rememberSessions?: boolean;
      }>("/auth/config"),
    staleTime: Infinity,
  });

export const useDepartment = (id: string) => {
  const { lang } = useLang();
  return useQuery({
    queryKey: ["departments", id],
    queryFn: () => api.get<Department>(`/departments/${encodeURIComponent(id)}`),
    select: (d) => localizeDepartment(d, lang),
    enabled: !!id,
  });
};

export const useAgents = (params: ListQueryParams = {}) => {
  const { lang } = useLang();
  return useQuery({
    queryKey: [...keys.agents, params] as const,
    // `groupBy` alias -- see `toQueryString`'s doc comment.
    queryFn: () => api.get<Page<Agent>>(`/agents?${toQueryString(params)}`),
    select: (page) => ({
      ...page,
      items: page.items.map((a) => localizeAgent(a, lang)),
    }),
  });
};

export const useAgent = (id: string) => {
  const { lang } = useLang();
  return useQuery({
    queryKey: keys.agent(id),
    queryFn: () => api.get<AgentDetail>(`/agents/${id}`),
    select: (a) => {
      const localized = localizeAgent(a, lang) as AgentDetail;
      if (lang !== "en" && a.missionTranslations) {
        const mission = a.missionTranslations[lang];
        if (mission) return { ...localized, mission };
      }
      return localized;
    },
  });
};

export interface WorkspaceFileDTO {
  id: string; // FileAttachment id -- download via GET /files/{id}
  filename: string;
  contentType: string;
  sizeBytes: number;
  runId: string; // which of the agent's runs produced this file
  createdAt: string;
}

export interface WorkspaceFilesDTO {
  files: WorkspaceFileDTO[];
}

export const useAgentWorkspaceFiles = (agentId: string) =>
  useQuery({
    queryKey: ["agents", agentId, "workspace", "files"],
    queryFn: () => api.get<WorkspaceFilesDTO>(`/agents/${agentId}/workspace/files`),
    enabled: !!agentId,
    // A personal agent's files are its owner's: anybody else gets a final 404.
    retry: retryUnlessRefused,
  });

export interface Board {
  tasks: Task[];
  // Per column, INCLUDING what this page left out — without it a truncated
  // board is indistinguishable from a finished one.
  totals: Record<string, number>;
}

// `limit` is per column, so a busy "done" column cannot crowd out the two tasks
// actually in progress. `enabled` false for a member's personal department
// read by anybody else (`contentHidden`): its board is a 404 for them.
export const useDepartmentBoard = (id: string, limit = 25, enabled = true) => {
  const { lang } = useLang();
  return useQuery({
    queryKey: [...keys.board(id), limit],
    queryFn: () => api.get<Board>(`/departments/${encodeURIComponent(id)}/board?limit=${limit}`),
    select: (board) => ({
      ...board,
      tasks: board.tasks.map((t) => localizeTask(t, lang)),
    }),
    enabled: !!id && enabled,
    retry: retryUnlessRefused,
  });
};

export interface DepartmentToolsDTO {
  tools: Record<string, Record<string, unknown>>;
  //: tool key -> count of agents in this department whose narrowing
  //: overrides that key -- see backend departments.py's `_deviation_counts`.
  deviationCounts: Record<string, number>;
  //: total agents in the department, the "M" half of "N of M".
  agentCount: number;
}

export function useDepartmentTools(id: string) {
  return useQuery({
    queryKey: ["departments", id, "tools"],
    queryFn: () => api.get<DepartmentToolsDTO>(`/departments/${encodeURIComponent(id)}/tools`),
    enabled: !!id,
    // A short staleTime, not zero: `useSetDepartmentTools` already
    // invalidates this exact key on every successful save, so a save made
    // from this browser tab is never stale. This only avoids re-fetching
    // on every remount (e.g. switching away from and back to the
    // Guardrails tab) within the same short window.
    staleTime: 15 * 1000,
  });
}

export function useSetDepartmentTools(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (tools: Record<string, Record<string, unknown>>) =>
      api.put<DepartmentToolsDTO>(`/departments/${encodeURIComponent(id)}/tools`, { tools }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["departments", id, "tools"] }),
  });
}

export interface DepartmentLimitsDTO {
  //: what the department has set: null is the default, 0 no limit.
  recordsPerRun: number | null;
  defaultRecordsPerRun: number;
}

export const useDepartmentLimits = (id: string) =>
  useQuery({
    queryKey: ["departments", id, "limits"],
    queryFn: () => api.get<DepartmentLimitsDTO>(`/departments/${encodeURIComponent(id)}/limits`),
    enabled: !!id,
  });

export function useSetDepartmentLimits(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (recordsPerRun: number | null) =>
      api.put<DepartmentLimitsDTO>(`/departments/${encodeURIComponent(id)}/limits`, {
        recordsPerRun,
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["departments", id, "limits"] }),
  });
}

export const useDepartmentAgents = (id: string) =>
  useQuery({
    queryKey: ["departments", id, "agents"],
    queryFn: () => api.get<Agent[]>(`/departments/${encodeURIComponent(id)}/agents`),
    enabled: !!id,
  });

export interface CurrentUser {
  subject: string;
  /** The sign-in address from the token's `email` claim or the member row. */
  email?: string | null;
  role: string;
  kind: string;
  // ---- department-scoped workspace (§5, additive; every field has a default
  // on the wire, so an older backend simply leaves them falsy) ----
  tenantId?: string;
  displayName?: string;
  /** `null` only for a principal that cannot stand in a department at all. */
  memberId?: string | null;
  /** SEES everywhere, including departments created after login. Not the same
   *  person as `decidesAllDepartments`: an `auditor` holds `approval:view_any`
   *  and no decide right at all. */
  viewsAllDepartments?: boolean;
  /** SIGNS OFF everywhere. Absent from an older backend, which is why every
   *  reader must treat it as `=== true` rather than as "not false". */
  decidesAllDepartments?: boolean;
  seats?: Seat[];
  /** Drives the /welcome redirect (design: gamified-onboarding-wizard-design.md). */
  onboardingStatus?: "pending" | "completed" | "skipped";
  /** The caller's own welcome, shown by an edition that greets members. */
  memberOnboardingStatus?: "pending" | "completed" | "skipped" | null;
  /** The organisation's IANA zone: what a new schedule is read in by default. */
  organisationTimezone?: string;
}

export function useAuth() {
  return useQuery({ queryKey: ["auth", "me"], queryFn: () => api.get<CurrentUser>("/me") });
}

// `useIsAdmin()` lived here and is DELETED, not deprecated. It was
// `data?.role === "org_admin"` — a comparison of the TOKEN's role string, which
// is the one place the frontend bypassed the permission model. Once a role can
// be assigned on a row, that comparison is wrong in both directions: an
// administrator demoted to a tenant role still saw every admin control (his
// token still says `org_admin`), and any assigned role however privileged
// silently lost all of them. Use `useMay(permission)` from
// `@/lib/governance-hooks`, which reads the RESOLVED set and keeps the same
// fail-safe-hide behaviour while the answer is unknown.

/** Where the caller stands, with the two answers the workspace has to tell apart.
 *
 * `unassigned` is NOT "the queue is empty": it is "nobody has put this person in
 * a department". They are the same blank screen today, and one of them is the
 * system working while the other is somebody locked out of their own job. It is
 * read from `/me` rather than inferred from a 403, because a seat-holder whose
 * queue is quiet gets a 200 with `[]` and must not be told he has no seat.
 *
 * `pending` keeps the screen from claiming either answer before `/me` has landed.
 */
export function useStanding(): {
  pending: boolean;
  seats: Seat[];
  unrestricted: boolean;
  decidesEverywhere: boolean;
  unassigned: boolean;
  displayName: string;
  role: string;
} {
  const { data, isPending, isSuccess } = useAuth();
  const seats = data?.seats ?? [];
  const unrestricted = data?.viewsAllDepartments === true;
  return {
    pending: isPending,
    seats,
    unrestricted,
    // Kept apart from `unrestricted` because the backend keeps them apart, and
    // for its one holder: an `auditor` sees every department and may decide in
    // none. Collapsing the two drew Approve and Reject on every row for the one
    // role whose whole value is that its account cannot have caused what it is
    // auditing, and every click 403'd.
    decidesEverywhere: data?.decidesAllDepartments === true,
    // `isSuccess`, not `!isPending`: a failed /me leaves the same empty `seats`
    // as a genuinely seatless person, and telling somebody "nobody has assigned
    // you to a department" because the network dropped is the exact class of lie
    // this pair of states exists to stop.
    unassigned: isSuccess && !unrestricted && seats.length === 0,
    displayName: data?.displayName || data?.subject || "",
    role: data?.role ?? "",
  };
}

/** Whether the caller may act on a row, and the wire now says exactly.
 *
 * `decidesEverywhere` and not `unrestricted`. The two are different people and
 * the backend has always known it — `authz/scope.py` carries two flags and
 * documents at length why they must not become one — but `/me` sent only the
 * first, so this returned true for an `auditor`, who holds `approval:view_any`,
 * sees every department, and is 403'd by `require_departmental(approval:decide)`
 * on every click. The role's entire value is that its account cannot have caused
 * what it is auditing; offering it Approve was the screen contradicting that.
 *
 * Below that, authority is only the seats, so the seat role in that row's own
 * department is the whole answer: a `dept_viewer` reads the queue and may not
 * empty it, and hiding the buttons is the honest way to say so.
 */
export function mayActOn(
  seats: Seat[],
  decidesEverywhere: boolean,
  departmentId: string | null,
): boolean {
  if (decidesEverywhere) return true;
  if (!departmentId) return false;
  return seats.some((s) => s.departmentId === departmentId && s.seatRole === "dept_approver");
}

export function useOrganizationSettings() {
  return useQuery({
    queryKey: ["settings", "organization"],
    queryFn: () => api.get<OrganizationSettingsDTO>("/settings/organization"),
  });
}

// Self-service API keys (Settings -> API keys), authenticating the outward
// MCP gateway (`/mcp/external`, api/mcp_external.py). Always the CALLER's own
// keys -- there is no id-scoped read here to mirror, since the backend
// derives `memberId` from the bearer token on every one of these routes
// (api/v1/api_keys.py), never from a path parameter.
export interface ApiKeyDTO {
  id: string;
  name: string;
  tokenPrefix: string;
  enabled: boolean;
  allowedOrigins: string[];
  lastUsedAt: string | null;
  createdAt: string;
  // null = never expires. Set by the member at creation, not a tenant-wide policy.
  expiresAt: string | null;
}

export interface ApiKeyCreatedDTO extends ApiKeyDTO {
  // Present ONLY in the create response -- shown once, never retrievable again.
  token: string;
}

const API_KEYS_KEY = ["settings", "api-keys"] as const;

export function useApiKeys() {
  return useQuery({
    queryKey: API_KEYS_KEY,
    queryFn: () => api.get<ApiKeyDTO[]>("/settings/api-keys"),
  });
}

export function useCreateApiKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { name: string; allowedOrigins: string[]; expiresAt?: string | null }) =>
      api.post<ApiKeyCreatedDTO>("/settings/api-keys", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: API_KEYS_KEY }),
  });
}

export function useUpdateApiKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      keyId,
      ...body
    }: {
      keyId: string;
      name?: string;
      enabled?: boolean;
      allowedOrigins?: string[];
      // Omit to leave untouched, `null` to clear (never expires).
      expiresAt?: string | null;
    }) => api.patch<ApiKeyDTO>(`/settings/api-keys/${keyId}`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: API_KEYS_KEY }),
  });
}

export function useDeleteApiKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (keyId: string) => api.delete<void>(`/settings/api-keys/${keyId}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: API_KEYS_KEY }),
  });
}

export function useUpdateOrganizationSettings() {
  const qc = useQueryClient();
  return useMutation({
    // `active_smtp_credential_id` stays optional (Pick, not Required) so the
    // existing OrganizationPanel save (name/region only) keeps omitting it --
    // per settings.py's `model_fields_set` check, omitting the key leaves the
    // mail-server pointer untouched, while including it with `null` clears it.
    mutationFn: (
      body: Pick<OrganizationSettingsDTO, "name" | "region"> &
        Partial<Pick<OrganizationSettingsDTO, "active_smtp_credential_id" | "timezone">>,
    ) => api.put<OrganizationSettingsDTO>("/settings/organization", body),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["settings", "organization"] });
      // /me carries the organisation's timezone, the schedule editors' default.
      return qc.invalidateQueries({ queryKey: ["auth", "me"] });
    },
  });
}

export interface CopilotSettingsDTO {
  maxActiveFollowups: number;
  /** Which organisation skills a person may switch on for their own
   *  Copilot: those released one by one, or all. Omitted on a write, it
   *  stays as it is. */
  personalSkillChoice?: "released" | "all";
  /** The systems (tool keys) nobody may use through a login of their own.
   *  Omitted on a write, they stay as they are. */
  blockedSystems?: string[];
}

export function useCopilotSettings() {
  return useQuery({
    queryKey: ["settings", "copilot"],
    queryFn: () => api.get<CopilotSettingsDTO>("/settings/copilot"),
  });
}

export function useUpdateCopilotSettings() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: CopilotSettingsDTO) =>
      api.put<CopilotSettingsDTO>("/settings/copilot", body),
    // Exactly this key: the skill lists under it are not this setting's.
    onSuccess: () => qc.invalidateQueries({ queryKey: ["settings", "copilot"], exact: true }),
  });
}

/** A system the administrators may block for people's own logins and for Oscar. */
export interface BlockableSystem {
  toolKey: string;
  label: string;
  blocked: boolean;
  /** Closed by these entries of the list though it is not in the list itself. */
  blockedBy?: string[];
}

const BLOCKABLE_SYSTEMS = ["settings", "copilot", "systems"] as const;

export function useBlockableSystems() {
  return useQuery({
    queryKey: BLOCKABLE_SYSTEMS,
    queryFn: () => api.get<BlockableSystem[]>("/settings/copilot/systems"),
  });
}

/** Block one system or open it. One at a time: a whole list sent back would open what
 *  somebody else has blocked meanwhile. */
export function useBlockSystem() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (one: { toolKey: string; blocked: boolean }) =>
      api.put<BlockableSystem[]>("/settings/copilot/systems", one),
    onSuccess: (systems) => {
      qc.setQueryData(BLOCKABLE_SYSTEMS, systems);
      qc.invalidateQueries({ queryKey: ["settings", "copilot"], exact: true });
      qc.invalidateQueries({ queryKey: ["connections"] });
    },
    // Refused, the list was out of date: somebody else changed it, or the system is gone.
    onError: () => qc.invalidateQueries({ queryKey: BLOCKABLE_SYSTEMS }),
  });
}

/** One of the organisation's skills, with whether the Copilot offers it. */
export interface CopilotSkillDTO {
  skillId: string;
  name: string;
  description: string;
  category?: string | null;
  /** The skill's current version. */
  semver: string;
  /** The systems the skill's procedure calls. */
  systems: string[];
  enabled: boolean;
  /** Set while the Copilot still runs an older version than `semver`. */
  pinnedSemver?: string | null;
  /** Released for people to switch on for themselves. */
  released?: boolean;
}

export function useReleaseCopilotSkill() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ skillId, released }: { skillId: string; released: boolean }) =>
      api.put<CopilotSkillDTO>(`/settings/copilot/skills/${skillId}/release`, { released }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["settings", "copilot", "skills"] }),
  });
}

export function useCopilotSkills() {
  return useQuery({
    queryKey: ["settings", "copilot", "skills"],
    queryFn: () => api.get<CopilotSkillDTO[]>("/settings/copilot/skills"),
  });
}

export function useSetCopilotSkill() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ skillId, enabled }: { skillId: string; enabled: boolean }) =>
      api.put<CopilotSkillDTO>(`/settings/copilot/skills/${skillId}`, { enabled }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["settings", "copilot", "skills"] }),
  });
}

/** Several skills at once: the ones named, or every skill when omitted. */
export function useSetCopilotSkills() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { enabled: boolean; skillIds?: string[] }) =>
      api.put<CopilotSkillDTO[]>("/settings/copilot/skills", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["settings", "copilot", "skills"] }),
  });
}

/** What an admin sees of a skill a person wrote for their own Copilot. */
export interface CopilotPersonalSkillOwnerDTO {
  memberId: string;
  memberName: string;
  name: string;
  enabled: boolean;
}

export function useCopilotPersonalSkillOwners() {
  return useQuery({
    queryKey: ["settings", "copilot", "personal-skills"],
    queryFn: () => api.get<CopilotPersonalSkillOwnerDTO[]>("/settings/copilot/personal-skills"),
  });
}

// ---- Personal departments (admin) ----
export interface PersonalDepartmentsSettingDTO {
  enabled: boolean;
  maxAgents: number;
}

export interface PersonalBudgetDefaultsDTO {
  softLimitTokens: number | null;
  hardLimitTokens: number | null;
}

/** Metadata only: never the agents, chats or files inside a personal department. */
export interface PersonalDepartmentAdminDTO {
  id: string;
  ownerMemberId: string;
  /** May be "" for a member with no display name. */
  ownerName: string;
  /** False once the owner has left the organisation. */
  ownerActive: boolean;
  /** Something an administrator changed waits for the owner's confirmation. */
  pendingConfirmation: boolean;
  agentCount: number;
  followsDefaultFrame: boolean;
  followsDefaultBudget: boolean;
  createdAt: string;
}

const PERSONAL_KEY = ["personal-departments"] as const;

export function usePersonalDepartmentsSetting(enabled = true) {
  return useQuery({
    queryKey: ["settings", "personal-departments"],
    queryFn: () => api.get<PersonalDepartmentsSettingDTO>("/settings/personal-departments"),
    enabled,
  });
}

export function useUpdatePersonalDepartmentsSetting() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { enabled: boolean; maxAgents?: number }) =>
      api.put<PersonalDepartmentsSettingDTO>("/settings/personal-departments", body),
    onSuccess: async () => {
      await qc.invalidateQueries({ queryKey: ["settings", "personal-departments"] });
      await qc.invalidateQueries({ queryKey: PERSONAL_KEY });
    },
  });
}

export function usePersonalDefaultFrame(enabled = true) {
  return useQuery({
    queryKey: [...PERSONAL_KEY, "default-frame"],
    queryFn: () => api.get<DepartmentToolsDTO>("/personal-departments/default-frame"),
    enabled,
  });
}

export function useSetPersonalDefaultFrame() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (tools: Record<string, Record<string, unknown>>) =>
      api.put<DepartmentToolsDTO>("/personal-departments/default-frame", { tools }),
    onSuccess: () => qc.invalidateQueries({ queryKey: PERSONAL_KEY }),
  });
}

export function usePersonalDefaultBudget(enabled = true) {
  return useQuery({
    queryKey: [...PERSONAL_KEY, "default-budget"],
    queryFn: () => api.get<PersonalBudgetDefaultsDTO>("/personal-departments/default-budget"),
    enabled,
  });
}

export function useSetPersonalDefaultBudget() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: PersonalBudgetDefaultsDTO) =>
      api.put<PersonalBudgetDefaultsDTO>("/personal-departments/default-budget", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: PERSONAL_KEY }),
  });
}

export function usePersonalDepartments(enabled = true) {
  return useQuery({
    queryKey: PERSONAL_KEY,
    queryFn: () => api.get<PersonalDepartmentAdminDTO[]>("/personal-departments"),
    enabled,
  });
}

export function useFollowPersonalDefault(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () =>
      api.post<PersonalDepartmentAdminDTO>(
        `/personal-departments/${encodeURIComponent(id)}/follow-default`,
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: PERSONAL_KEY }),
  });
}

// ---- Personal departments (member) ----
export interface PersonalDepartmentMineDTO {
  enabled: boolean;
  department: Department | null;
}
/** A capa a personal template connects to, and whether a hire may bind it now. */
export interface TemplateConnectionDTO {
  integration: string;
  label: string;
  /** "credential" or "oauth"; "" for a capa the organisation has not installed. */
  kind: string;
  provider: string | null;
  credentialType: string | null;
  available: boolean;
  /** The key its tools have in a frame ("" when not installed). */
  toolKey?: string;
  /** Installed and enabled in the organisation. */
  installed?: boolean;
}

/** One trigger an agent template ships. */
export interface TemplateTriggerPreview {
  kind: string;
  taskText: string;
  cronExpression?: string | null;
  source?: string | null;
  eventType?: string | null;
  /** An event trigger's settings as the template writes them (each a
   *  string): what the wizard's form for it starts with. */
  config?: Record<string, string> | null;
  /** A copied event trigger's condition, as its source words it: shown,
   *  carried over as it is. */
  precondition?: string | null;
}
/** The settings the person hiring filled in for one template trigger, named
 *  by its position in the template's `agent.triggers`. */
export interface HireTriggerSettingsBody {
  trigger: number;
  settings: Record<string, string | boolean | string[]>;
}
/** A template trigger the hire created switched off: its settings are not
 *  enough to listen with yet. */
export interface TriggerOffDTO {
  trigger: number;
  source: string;
  eventType: string;
  reason: string;
}
/** What an agent template fills the hire wizard with. */
export interface TemplateAgentPreview {
  name: string;
  roleTitle: string;
  mission: string;
  triggers: TemplateTriggerPreview[];
}
/** An enabled department agent template (`GET /capas/agent-templates`). */
export interface AgentTemplateDTO {
  capaId: string;
  name: string;
  label: string;
  summary: string;
  agent: TemplateAgentPreview;
  /** The capas it connects to: an organisation login enabled for the
   *  department is chosen for one of these at hire ... */
  connectionsAny?: TemplateConnectionDTO[];
  /** ... or for several of them. */
  connectionsSeveral?: boolean;
  /** A login may be added for each of these. */
  connectionsOptional?: TemplateConnectionDTO[];
}
export function useAgentTemplates(enabled = true) {
  return useQuery({
    queryKey: ["capas", "agent-templates"],
    queryFn: () => api.get<AgentTemplateDTO[]>("/capas/agent-templates"),
    enabled,
  });
}
/** Hire an agent from a department template, with the wizard's changes. */
export function useInstantiateAgentTemplate() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ capaId, ...body }: InstantiateTemplateBody) =>
      api.post<{ agentId: string; triggersOff?: TriggerOffDTO[] }>(
        `/capas/${capaId}/instantiate`,
        body,
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.agents }),
  });
}
/** What the hire wizard changed on top of a template. */
export interface HireOverridesBody {
  name?: string;
  roleTitle?: string;
  mission?: string;
  modelConfigId?: string | null;
  avatarColor?: string;
}
export interface InstantiateTemplateBody extends HireOverridesBody {
  capaId: string;
  departmentId: string;
  /** For a template that connects to capas: the organisation logins chosen. */
  connection?: HireConnectionBody;
  optionalConnections?: HireConnectionBody[];
  triggerSettings?: HireTriggerSettingsBody[];
}
/** What a hire grants the agent: tool keys and skill names. */
export interface HireGrantsDTO {
  tools: string[];
  skills: string[];
}

export interface PersonalTemplateDTO {
  capaId: string;
  name: string;
  label: string;
  summary: string;
  /** Pins this offer; the hire answers 409 `hire_changed` once it changed. */
  hireToken: string;
  grants: HireGrantsDTO;
  /** What the template fills the hire wizard with. */
  agent: TemplateAgentPreview;
  /** The member chooses a login for one of these at hire. */
  connectionsAny: TemplateConnectionDTO[];
  /** They may choose more than one of them. */
  connectionsSeveral?: boolean;
  /** The member may add a login for each of these. */
  connectionsOptional: TemplateConnectionDTO[];
}

/** The member's own login for one capa: a credential or an OAuth connection. */
export interface HireConnectionBody {
  integration: string;
  credentialId?: string;
  oauthConnectionId?: string;
}

export interface HirePersonalBody extends HireOverridesBody {
  capaId: string;
  hireToken: string;
  name?: string;
  connection?: HireConnectionBody;
  optionalConnections?: HireConnectionBody[];
  confirmShare?: boolean;
  triggerSettings?: HireTriggerSettingsBody[];
}

export function useMyPersonalDepartment(enabled = true) {
  return useQuery({
    queryKey: ["personal-department"],
    queryFn: () => api.get<PersonalDepartmentMineDTO>("/personal-department"),
    enabled,
  });
}

/** Open (create on first use) the caller's personal department, so it is
 *  listed among their departments before the first hire. Idempotent. */
export function useOpenMyPersonalDepartment() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<PersonalDepartmentMineDTO>("/personal-department", {}),
    onSuccess: (data) => {
      qc.setQueryData(["personal-department"], data);
    },
  });
}

export function usePersonalTemplates(enabled = true) {
  return useQuery({
    queryKey: ["personal-department", "templates"],
    queryFn: () => api.get<PersonalTemplateDTO[]>("/personal-department/templates"),
    enabled,
  });
}

/** A stored tool policy as the runtime reads it (snake_case keys), plus the
 *  fields it does not read, such as `default_connection_id`. */
export type ConfirmationPolicy = Record<string, unknown>;

export interface PersonalConfirmationSetupDTO {
  tool: string;
  serverUrl: string | null;
  transport: string | null;
  scopes: unknown;
  /** Names only, never values. */
  configKeys: string[];
  logins: { name: string; ownedByOwner: boolean }[];
}

export interface PersonalConfirmationDTO {
  needed: boolean;
  /** Pins what the owner was shown: the confirm answers 409 when it moved. */
  token: string;
  tools: { key: string; applied: ConfirmationPolicy | null; pending: ConfirmationPolicy | null }[];
  skills: { name: string; description: string | null; status: "new" | "changed" }[];
  agents: {
    agentId: string;
    name: string;
    /** Any of core, frame, tools, skills, threshold. */
    changes: string[];
    approvalThreshold: number | string | null;
    tools?: Record<string, ConfirmationPolicy> | null;
    setup?: PersonalConfirmationSetupDTO[] | null;
  }[];
  department: {
    goal: string;
    frame: Record<string, unknown>;
    frameCapaDefaults: Record<string, unknown> | null;
  } | null;
}

export function usePersonalConfirmation(enabled = true) {
  return useQuery({
    queryKey: ["personal-department", "confirmation"],
    queryFn: () => api.get<PersonalConfirmationDTO>("/personal-department/confirmation"),
    enabled,
  });
}

/** The owner confirms what the summary with `token` showed them. */
export function useConfirmPersonal() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (token: string) =>
      api.post<PersonalConfirmationDTO>("/personal-department/confirm", { token }),
    onSuccess: async () => {
      await Promise.all([
        qc.invalidateQueries({ queryKey: ["personal-department"] }),
        // Confirmed tools and bindings change what each agent may use.
        qc.invalidateQueries({
          queryKey: ["agents"],
          predicate: (q) => q.queryKey[2] === "tool-access",
        }),
        qc.invalidateQueries({ queryKey: ["personal-departments"] }),
      ]);
    },
  });
}

export function useHirePersonalTemplate() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: HirePersonalBody) =>
      api.post<{ agentId: string; departmentId: string; triggersOff?: TriggerOffDTO[] }>(
        "/personal-department/agents",
        body,
      ),
    // The offer changed under the member: refetch it so the next hire sends
    // the fresh `hireToken` (the one-click button and the dialog share this).
    onError: (err) => {
      if (errorCode(err) === "hire_changed")
        void qc.invalidateQueries({ queryKey: ["personal-department", "templates"] });
    },
    onSuccess: async (data) => {
      await Promise.all([
        qc.invalidateQueries({ queryKey: ["personal-department"] }),
        // The admin's list counts each personal department's agents.
        qc.invalidateQueries({ queryKey: ["personal-departments"] }),
        qc.invalidateQueries({ queryKey: keys.agents }),
        qc.invalidateQueries({ queryKey: ["departments", data.departmentId, "agents"] }),
      ]);
    },
  });
}

/** The organisation's two-factor policy (`organization.settings.two_factor`). */
export interface TwoFactorPolicyDTO {
  requirement: "off" | "optional" | "admins" | "everyone";
  methods: ("totp" | "email" | "passkey")[];
  graceDays: number;
}

export interface TwoFactorSettingsDTO extends TwoFactorPolicyDTO {
  /** Whether outgoing mail is configured; email cannot be allowed without it. */
  emailAvailable: boolean;
  /** Whether the public URL can carry a passkey (HTTPS, or localhost). */
  passkeyAvailable: boolean;
}

export function useTwoFactorSettings() {
  return useQuery({
    queryKey: ["settings", "two-factor"],
    queryFn: () => api.get<TwoFactorSettingsDTO>("/settings/organization/two-factor"),
  });
}

export function useUpdateTwoFactorSettings() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: TwoFactorPolicyDTO) =>
      api.put<TwoFactorSettingsDTO>("/settings/organization/two-factor", body),
    onSuccess: (saved) => qc.setQueryData(["settings", "two-factor"], saved),
  });
}

export const useModels = () =>
  useQuery({ queryKey: keys.models, queryFn: () => api.get<ModelDTO[]>("/models") });

export const useModelProviders = () =>
  useQuery({
    queryKey: ["model-providers"],
    queryFn: () => api.get<ModelProviderDTO[]>("/models/providers"),
  });

export const useIntegrations = () =>
  useQuery({ queryKey: keys.integrations, queryFn: () => api.get<Integration[]>("/integrations") });

export const useSkills = (params: ListQueryParams = {}) => {
  const { lang } = useLang();
  return useQuery({
    queryKey: [...keys.skills, params] as const,
    // Unaliased `group_by` on the wire -- see `toQueryString`'s doc comment.
    queryFn: () => api.get<Page<Skill>>(`/skills?${toQueryString(params, "group_by")}`),
    select: (page) => ({
      ...page,
      items: page.items.map((s) => localizeSkill(s, lang)),
    }),
  });
};

export const useKnowledgeBases = (params: ListQueryParams = {}) => {
  const { lang } = useLang();
  return useQuery({
    queryKey: [...keys.bases, params] as const,
    // Unaliased `group_by` on the wire -- see `toQueryString`'s doc comment.
    queryFn: () =>
      api.get<Page<KnowledgeBase>>(`/knowledge/bases?${toQueryString(params, "group_by")}`),
    select: (page) => ({
      ...page,
      items: page.items.map((kb) => localizeKnowledgeBase(kb, lang)),
    }),
  });
};

/** Create a KB in the control plane (§11).  Sources and grants are separate
 * resources, so callers must not pretend that a local wizard selection has
 * already attached either one. */
export function useCreateKnowledgeBase() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: {
      name: string;
      description?: string;
      embeddingModel?: string;
      indexType?: string;
      indexConfig?: Record<string, unknown>;
      credentialId?: string;
      classification?: string;
    }) => api.post<KnowledgeBase>("/knowledge/bases", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.bases }),
  });
}

// PATCH /knowledge/bases/{id} -- name/description only. Not sensitivity,
// embeddingModel, or sourceIds: those are set at creation, changed by a sync,
// or (deliberately) not editable at all, matching the backend's
// UpdateKnowledgeBaseRequest.
export function useUpdateKnowledgeBase() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      kbId,
      ...body
    }: {
      kbId: string;
      name?: string;
      description?: string;
      embeddingModel?: string;
    }) => api.patch<KnowledgeBase>(`/knowledge/bases/${encodeURIComponent(kbId)}`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.bases }),
  });
}

// DELETE /knowledge/bases/{kbId} -- irreversible (§12.5.1): tombstones the
// whole base and every chunk any source ever contributed to it, whichever
// sources those were. Does not touch the sources themselves -- they can
// still feed other bases, or be synced into a new one.
export function useDeleteKnowledgeBase() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (kbId: string) =>
      api.delete<{ kbId: string; documents: number; chunks: number }>(
        `/knowledge/bases/${encodeURIComponent(kbId)}`,
      ),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.bases });
      qc.invalidateQueries({ queryKey: keys.sources });
    },
  });
}

// DELETE /knowledge/bases/{kbId}/sources/{sourceId} -- removes one source's
// content from one base, the reverse of useSyncSource's `kbId` param.
// Neither the source nor the base is deleted; a retry on an already-unlinked
// pair is a 200 no-op, not an error. Invalidates both lists: the base's own
// `sourceIds` changes, and the source's `docCount` may too (recomputed
// tenant-wide by the backend, not scoped to just this base).
export function useUnlinkSourceFromBase() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ kbId, sourceId }: { kbId: string; sourceId: string }) =>
      api.delete<{
        kbId: string;
        dataSourceId: string;
        documents: number;
        chunks: number;
        sha256: string | null;
        auditSeq: number | null;
      }>(`/knowledge/bases/${encodeURIComponent(kbId)}/sources/${encodeURIComponent(sourceId)}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.bases });
      qc.invalidateQueries({ queryKey: keys.sources });
    },
  });
}

export interface GrantDTO {
  id: string;
  kbId: string;
  granteeType: "department" | "agent";
  granteeId: string;
}

// POST /knowledge/grants — idempotent create (backend returns the existing
// grant if the {kb, granteeType, granteeId} tuple already exists). There is
// no delete-grant endpoint, so this is intentionally one-directional: only
// wire this up to "enable" actions, never to "disable".
export function useCreateGrant() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { kbId: string; granteeType: "department" | "agent"; granteeId: string }) =>
      api.post<GrantDTO>("/knowledge/grants", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.bases }),
  });
}

// Each source carries its newest sync job, so the list itself follows a sync
// in flight -- however it was started (wizard, "Add source", Sync, another
// tab) and after the page was left -- and stops asking once none is. When one
// settles the knowledge bases are refreshed too, for their document counts.
export function useDataSources(params: ListQueryParams = {}, { pollMs = 2000 } = {}) {
  const qc = useQueryClient();
  const query = useQuery({
    queryKey: [...keys.sources, params] as const,
    // Unaliased `group_by` on the wire -- see `toQueryString`'s doc comment.
    queryFn: () =>
      api.get<Page<DataSource>>(`/knowledge/sources?${toQueryString(params, "group_by")}`),
    refetchInterval: (q) => (q.state.data?.items.some(syncInFlight) ? pollMs : false),
  });
  const inFlight = query.data?.items.some(syncInFlight) ?? false;
  const wasInFlight = useRef(false);
  useEffect(() => {
    if (wasInFlight.current && !inFlight) qc.invalidateQueries({ queryKey: keys.bases });
    wasInFlight.current = inFlight;
  }, [inFlight, qc]);
  return query;
}

// GET /knowledge/bases/{kb_id}/documents -- an already-existing, unpaginated
// bare array (list[KnowledgeDocumentDTO] on the wire), untouched by the
// KB content-view plan. Distinct from useKnowledgeBases/useDataSources'
// Page<T> envelope.
export const useKbDocuments = (kbId: string, opts: { includeDeleted?: boolean } = {}) =>
  useQuery({
    queryKey: ["kbDocuments", kbId, opts] as const,
    queryFn: () => {
      const q = new URLSearchParams();
      if (opts.includeDeleted) q.set("includeDeleted", "true");
      return api.get<KnowledgeDocument[]>(
        `/knowledge/bases/${encodeURIComponent(kbId)}/documents?${q.toString()}`,
      );
    },
    enabled: Boolean(kbId),
  });

export interface KbChunkQueryParams {
  search?: string;
  sourceUri?: string;
  page?: number;
  pageSize?: number;
}

// The chunk list also reports how many live chunks of the base the caller may
// not open at the source (shown to nobody, not even this admin).
export interface KbChunkPage extends Page<KbChunk> {
  hiddenBySourceAccess: number;
  /** Set when the caller lacks their own login at a source in this base that
   *  follows the source's permissions. */
  sourceAccessHint?: SourceAccessHint | null;
}

// GET /knowledge/bases/{kb_id}/chunks -- paginated KbChunkPage (Task 1).
export const useKbChunks = (kbId: string, params: KbChunkQueryParams = {}) =>
  useQuery({
    queryKey: ["kbChunks", kbId, params] as const,
    queryFn: () => {
      const pageSize = params.pageSize ?? 20;
      const q = new URLSearchParams();
      if (params.search) q.set("search", params.search);
      if (params.sourceUri) q.set("sourceUri", params.sourceUri);
      q.set("limit", String(pageSize));
      q.set("offset", String(((params.page ?? 1) - 1) * pageSize));
      return api.get<KbChunkPage>(
        `/knowledge/bases/${encodeURIComponent(kbId)}/chunks?${q.toString()}`,
      );
    },
    enabled: Boolean(kbId),
  });

// GET /knowledge/bases/{kb_id}/chunks/{chunk_id}/similar -- bare SimilarChunk[]
// (Task 2). Disabled until a chunkId is picked (e.g. from a chunk detail view).
export const useSimilarChunks = (kbId: string, chunkId: string | null) =>
  useQuery({
    queryKey: ["similarChunks", kbId, chunkId] as const,
    queryFn: () =>
      api.get<SimilarChunk[]>(
        `/knowledge/bases/${encodeURIComponent(kbId)}/chunks/${encodeURIComponent(chunkId ?? "")}/similar`,
      ),
    enabled: Boolean(kbId) && Boolean(chunkId),
  });

// Server-side filtering, not client-side: a global page of 50 can contain
// nothing from the agent whose screen you are on, so its feed looked empty while
// its own history sat just past the cut.
export const useActivity = (opts: { agentId?: string; limit?: number } = {}) => {
  const { lang } = useLang();
  const params = new URLSearchParams();
  if (opts.agentId) params.set("agentId", opts.agentId);
  params.set("limit", String(opts.limit ?? 50));
  const query = params.toString();
  return useQuery({
    queryKey: [...keys.activity, opts.agentId ?? "all", opts.limit ?? 50],
    queryFn: () => api.get<ActivityItem[]>(`/activity?${query}`),
    select: (rows) => rows.map((r) => localizeActivity(r, lang)),
  });
};

/** `enabled: false` sends nothing: for a surface that only shows approvals to
 *  a caller holding `approval:view` (the chat), not the inbox itself. */
export const useApprovals = (
  status = "pending",
  options: { enabled?: boolean; refetchInterval?: number | false } = {},
) => {
  const { lang } = useLang();
  return useQuery({
    queryKey: keys.approvals(status),
    queryFn: () => api.get<Approval[]>(`/approvals?status=${status}`),
    select: (rows) => rows.map((r) => localizeLabeled(r, lang)),
    enabled: options.enabled ?? true,
    refetchInterval: options.refetchInterval ?? false,
  });
};

/** The open questions this caller may answer for.
 *
 * Only `status=open` is served — the backend refuses anything else rather than
 * quietly returning the open ones, so there is no parameter here to get wrong.
 *
 * `refetchInterval` defaults to off (the sidebar badge only needs it on
 * navigation/focus) — the Conversation composer passes one while a session's run is
 * outstanding, so a question that opens mid-chat surfaces without a reload.
 */
export const useClarifications = (refetchInterval: number | false = false) =>
  useQuery({
    queryKey: keys.clarifications,
    queryFn: () => api.get<Clarification[]>("/clarifications?status=open"),
    refetchInterval,
  });

/** The task board across every department this caller can see -- `GET /tasks`. */
export const useTaskBoard = (departmentId?: string) =>
  useQuery({
    queryKey: keys.tasks(departmentId),
    queryFn: () =>
      api.get<TaskBoardRow[]>(`/tasks${departmentId ? `?department_id=${departmentId}` : ""}`),
  });

// `staleTime` matters here specifically: this payload carries every
// connected plugin's full guardrail preset/library data (large for a
// plugin like odoo_mcp -- dozens of TOML-authored entries), and the
// backend resolves it by re-parsing each plugin's manifest on every
// request (its own discovery-scan result is cached for 5s, but the
// per-connection manifest parse on top of that isn't). Without a
// `staleTime`, TanStack Query's default of 0 refetches this on every
// remount -- e.g. every time an operator switches to a Guardrails tab --
// making a ~1-2s backend call feel like it happens on every click. Plugin
// data changes only when a plugin folder changes on disk, never at
// runtime (same reasoning as the backend's own discovery cache), so a
// multi-minute staleTime costs nothing in staleness for the reward of
// not re-paying that cost on every navigation.
export const useMcpConnections = () =>
  useQuery({
    queryKey: keys.mcp,
    queryFn: () => api.get<McpConnection[]>("/mcp/connections"),
    staleTime: 5 * 60 * 1000,
  });

export interface ConnectionToolNamesDTO {
  names: string[];
  read: string[];
  modify: string[];
}

// No `staleTime` meant every "Edit" click on a tool's guardrails refetched
// this from scratch -- same `_manifest_connection` re-parse-on-every-request
// cost `useMcpConnections` above already documents, just paid again here
// because this is a separate query key. A plugin's manifest only changes
// when its folder changes on disk (never at runtime), so the same
// generous staleTime applies for the same reason.
export const useConnectionToolNames = (name: string) =>
  useQuery({
    queryKey: ["connections", name, "tool-names"],
    queryFn: () => api.get<ConnectionToolNamesDTO>(`/mcp/connections/${name}/tool-names`),
    enabled: !!name,
    staleTime: 5 * 60 * 1000,
  });

/** The installed/enabled agent-runtime plugins, for the hire-time picker
 * (`AgentModelStep`) and the agent detail page. The built-in default entry
 * (`id: null`) is always present and always first, so callers never need to
 * special-case an empty list -- only a genuinely failed fetch produces one,
 * and `RuntimePicker` already renders nothing for that case, which is safe
 * because an omitted `runtimePluginId` on `POST /agents` already means "use
 * the default runtime". */
export const useRuntimes = () =>
  useQuery({ queryKey: ["runtimes"], queryFn: () => api.get<RuntimeOption[]>("/runtimes") });

// ---- mutations ----

export function useCreateAgent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: Record<string, unknown>) => api.post<AgentDetail>("/agents", body),
    // A hire may carry a system's login (`connect`): never keep it cached.
    gcTime: 0,
    // `keys.agents` alone leaves a newly hired agent invisible on the
    // department detail page's team list until a manual reload: that view
    // reads `useDepartmentAgents` under `["departments", id, "agents"]`, a
    // key `["agents", ...]` invalidation never touches (react-query matches
    // by key prefix, and these two keys don't share one).
    onSuccess: (data) => {
      qc.invalidateQueries({ queryKey: keys.agents });
      if (data.departmentId) {
        qc.invalidateQueries({ queryKey: ["departments", data.departmentId, "agents"] });
      }
    },
  });
}

/** Clears an archived agent's `deletedAt`, bringing it back into the default
 * (non-archived) list view. */
export function useRestoreAgent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.post<Agent>(`/agents/${id}/restore`),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.agents }),
  });
}

/** Backend decides hard-delete vs. archive based on whether the agent has
 * any runs (see `DELETE /agents/{id}`) -- the caller doesn't need to know
 * which one happened, just that the agent is gone from the default list. */
export function useDeleteAgent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete<{ outcome: "deleted" | "archived" }>(`/agents/${id}`),
    onSuccess: (_data, id) => {
      // The agent is gone: drop its own queries rather than refetch them into
      // a 404 that would unmount the page before the caller can navigate away.
      qc.removeQueries({ queryKey: keys.agent(id) });
      // Not awaited, so the caller's onSuccess (navigation) runs at once.
      void qc.invalidateQueries({ queryKey: keys.agents });
    },
  });
}

export function useCreateDepartment() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { name: string; goal?: string; icon?: string }) =>
      api.post<Department>("/departments", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.departments }),
  });
}

/** Hard-deletes when nothing depends on the department; archives (soft-
 * deletes) otherwise -- and cascades the same hard-delete-or-archive
 * decision onto every one of the department's own live agents (backend's
 * `delete_department`), so this is the one call that can remove a whole
 * department's agents along with it. Invalidates both caches since the
 * cascade touches agents, not just the department row. */
export function useDeleteDepartment() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api.delete<{ outcome: string }>(`/departments/${encodeURIComponent(id)}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.departments });
      qc.invalidateQueries({ queryKey: keys.agents });
    },
  });
}

/** Clears an archived department's `deletedAt`, bringing it back into the
 * default (non-archived) list view. */
export function useRestoreDepartment() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api.post<Department>(`/departments/${encodeURIComponent(id)}/restore`),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.departments }),
  });
}

export function useUpdateDepartment(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: {
      name?: string;
      goal?: string;
      icon?: string;
      promptCachingEnabled?: boolean;
    }) => api.patch<Department>(`/departments/${encodeURIComponent(id)}`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.departments }),
  });
}

export function useCompleteOnboarding() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<{ onboardingStatus: string }>("/onboarding/complete"),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["auth", "me"] }),
  });
}

export function useSkipOnboarding() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<{ onboardingStatus: string }>("/onboarding/skip"),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["auth", "me"] }),
  });
}

export function useCompleteMemberOnboarding() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<{ memberOnboardingStatus: string }>("/onboarding/member/complete"),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["auth", "me"] }),
  });
}

export function useSkipMemberOnboarding() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<{ memberOnboardingStatus: string }>("/onboarding/member/skip"),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["auth", "me"] }),
  });
}

export function useAgentLifecycle() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ agentId, action }: { agentId: string; action: string }) =>
      api.post<Agent>(`/agents/${agentId}/lifecycle`, { action }),
    onSuccess: (_d, v) => {
      qc.invalidateQueries({ queryKey: keys.agents });
      qc.invalidateQueries({ queryKey: keys.agent(v.agentId) });
    },
  });
}

export function useCreateModel() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: ModelWriteBody) => api.post<ModelDTO>("/models", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.models }),
  });
}

/** The wizard's "Fetch available models" action (§ Add model provider Step
 * 2) -- the live model list for one provider, resolved server-side via the
 * given credential (or the tenant-wide bound one/platform key if omitted).
 * No caching: a fresh click should always hit the provider again. */
export function useDiscoverModels() {
  return useMutation({
    mutationFn: (body: { provider: string; credentialId?: string }) =>
      api.post<{ models: string[] }>("/models/discover", body),
  });
}

/** The model form's "Can think" suggestion while an admin types a model:
 *  the provider's declaration, the same rule a create without
 *  `supportsReasoning` applies server-side. */
export function useReasoningSupport(provider: string, model: string) {
  return useQuery({
    queryKey: ["models", "reasoning-support", provider, model],
    queryFn: () =>
      api.get<{ supportsReasoning: boolean }>(
        `/models/reasoning-support?provider=${encodeURIComponent(provider)}&model=${encodeURIComponent(model)}`,
      ),
    enabled: !!provider && !!model && provider !== "auto",
    staleTime: 60_000,
  });
}

/** One "Sign in with your ChatGPT subscription" attempt, as handed back by
 * `POST /models/chatgpt-subscription/device/start`.
 *
 * There is deliberately no `verificationUriComplete` here: the real OpenAI
 * flow (unlike RFC 8628's optional convenience field) offers no link with the
 * code pre-filled, so `verificationUri` is a FIXED page the person must open
 * and then type `userCode` into by hand. Any UI built on this must say so. */
export interface DeviceLoginStart {
  deviceAuthId: string;
  userCode: string;
  verificationUri: string;
  /** Seconds until the code dies. The CALLER turns this into an absolute
   * deadline and echoes it back on every poll -- see `DeviceLoginPoll`. */
  expiresIn: number;
  /** Seconds the provider wants between polls. */
  interval: number;
}

/** One poll attempt's outcome. `credentialId` is set only on "complete",
 * `error` only on "error"; "expired" and "error" both end the attempt. */
export interface DeviceLoginPoll {
  status: "pending" | "complete" | "expired" | "error";
  credentialId: string | null;
  error: string | null;
}

export function useStartChatGptDeviceLogin() {
  return useMutation({
    mutationFn: () => api.post<DeviceLoginStart>("/models/chatgpt-subscription/device/start", {}),
  });
}

/** One poll of a running device login. The endpoint is STATELESS -- it never
 * remembers a `deviceAuthId` between calls -- so `expiresAt` (computed
 * client-side from `device/start`'s `expiresIn`) has to be re-supplied every
 * time or the backend cannot tell an unconfirmed code from a dead one. */
export function usePollChatGptDeviceLogin() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { deviceAuthId: string; userCode: string; expiresAt: string }) =>
      api.post<DeviceLoginPoll>("/models/chatgpt-subscription/device/poll", body),
    onSuccess: (result) => {
      // A completed login created a Credential row server-side; nothing else
      // invalidates ["credentials"] on this path (no useCreateCredential call
      // is involved), so without this the new account would be missing from
      // every other credential list on the page until an unrelated refetch.
      if (result.status === "complete") {
        qc.invalidateQueries({ queryKey: ["credentials"] });
      }
    },
  });
}

export function useUpdateModel() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...body }: ModelWriteBody & { id: string }) =>
      api.patch<ModelDTO>(`/models/${id}`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.models }),
  });
}

export function useDeleteModel() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/models/${id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.models }),
  });
}

/** The Models table's "Test" action -- a real, free availability check
 * (§ discover_models(), the same lookup the wizard's "Fetch available
 * models" button uses) that writes ModelConfig.health server-side. */
export function useTestModel() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.post<ModelDTO>(`/models/${id}/test`, {}),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.models }),
  });
}

/** Assign an existing tenant model configuration to an agent. This is an
 * org-admin action on the API; invalidating both query shapes keeps the list
 * and agent-detail surfaces consistent after a hot swap. */
export function useSwitchAgentModel() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      agentId,
      modelConfigId,
      temperature,
      maxTokens,
      effort,
      extra,
      maxSteps,
      maxRunTokens,
    }: {
      agentId: string;
      modelConfigId: string;
      temperature?: number | null;
      maxTokens?: number | null;
      effort?: string | null;
      extra?: Record<string, unknown> | null;
      maxSteps?: number | null;
      maxRunTokens?: number | null;
    }) =>
      api.patch<AgentDetail>(`/agents/${agentId}/model-config`, {
        modelConfigId,
        ...(temperature !== undefined ? { temperature } : {}),
        ...(maxTokens !== undefined ? { maxTokens } : {}),
        ...(effort !== undefined ? { effort } : {}),
        ...(extra !== undefined ? { extra } : {}),
        ...(maxSteps !== undefined ? { maxSteps } : {}),
        ...(maxRunTokens !== undefined ? { maxRunTokens } : {}),
      }),
    onSuccess: (_data, variables) => {
      qc.invalidateQueries({ queryKey: keys.agent(variables.agentId) });
      qc.invalidateQueries({ queryKey: keys.agents });
      qc.invalidateQueries({ queryKey: keys.models });
    },
  });
}

export interface AgentInstructionRevision {
  ts: string;
  before: string;
  after: string;
  by: string | null;
}

export interface AgentInstructionHistoryPage {
  revisions: AgentInstructionRevision[];
  totalCount: number;
  nextBeforeSeq: number | null;
}

export function useUpdateAgentInstructions() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ agentId, instructions }: { agentId: string; instructions: string }) =>
      api.patch<AgentDetail>(`/agents/${agentId}/instructions`, { instructions }),
    onSuccess: (_data, variables) => {
      qc.invalidateQueries({ queryKey: keys.agent(variables.agentId) });
      qc.invalidateQueries({ queryKey: ["agents", variables.agentId, "instructions-history"] });
    },
  });
}

export function useRenameAgent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ agentId, name }: { agentId: string; name: string }) =>
      api.patch<AgentDetail>(`/agents/${agentId}/name`, { name }),
    onSuccess: (_data, variables) => {
      qc.invalidateQueries({ queryKey: keys.agent(variables.agentId) });
      qc.invalidateQueries({ queryKey: keys.agents });
    },
  });
}

// Cursor-paginated (before_seq, same shape as useAuditEvents/audit-hooks.ts)
// -- the Instructions tab's "Versions" panel loads one page at a time
// instead of the agent's whole edit history, so it stays fast once an
// agent has been edited a hundred times over.
const INSTRUCTION_HISTORY_PAGE_SIZE = 20;

export function useAgentInstructionHistory(agentId: string) {
  return useInfiniteQuery({
    queryKey: ["agents", agentId, "instructions-history"],
    initialPageParam: null as number | null,
    queryFn: ({ pageParam }) => {
      const params = new URLSearchParams({ limit: String(INSTRUCTION_HISTORY_PAGE_SIZE) });
      if (pageParam) params.set("beforeSeq", String(pageParam));
      return api.get<AgentInstructionHistoryPage>(
        `/agents/${agentId}/instructions/history?${params.toString()}`,
      );
    },
    getNextPageParam: (last: AgentInstructionHistoryPage) => last.nextBeforeSeq,
  });
}

// The Instructions tab's own "Attached files" section -- reference files
// (PDF, Excel, images) attached to the agent's standing instructions rather
// than to a single chat turn (`FileAttachment(owner_type="agent_instructions")`
// on the backend, Task 11). Same query-key shape as useAgentMemory/
// useDeleteAgentMemory below: a plain list query plus mutations that
// invalidate it on success.
const instructionFilesKey = (agentId: string) => ["agents", agentId, "instruction-files"];

export function useAgentInstructionFiles(agentId: string) {
  return useQuery({
    queryKey: instructionFilesKey(agentId),
    queryFn: () => listInstructionFiles(agentId),
  });
}

export function useUploadInstructionFile(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (file: File) => uploadInstructionFile(agentId, file),
    onSuccess: () => qc.invalidateQueries({ queryKey: instructionFilesKey(agentId) }),
  });
}

// `deleteFile` (api.ts) is owner-type-agnostic -- `DELETE /files/{id}` works
// on a chat attachment too -- but this hook is scoped to one agent's own
// instruction-files list so its cache invalidation only refetches that list.
export function useDeleteInstructionFile(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (fileId: string) => deleteFile(fileId),
    onSuccess: () => qc.invalidateQueries({ queryKey: instructionFilesKey(agentId) }),
  });
}

export type { FileAttachmentDTO };

/** Who put a note in memory: the agent itself ("agent"), learning from a
 *  run's outcome ("learned"), or a person ("manual"). */
export type MemoryOrigin = "agent" | "learned" | "manual";

/** One `memory_record` (`MemoryRecordDTO`). `status` "pending" is a proposed
 *  lesson waiting for a person (Übernehmen / Verwerfen); `archived` ones are
 *  recalled by no run and can be restored. The learning fields are absent on
 *  older servers. */
export interface MemoryRecord {
  id: string;
  content: string;
  status: string;
  createdAt: string;
  writtenBy: string;
  origin?: MemoryOrigin | string;
  reason?: string | null;
  sourceRunId?: string | null;
  archived?: boolean;
  archivedAt?: string | null;
  lastUsedAt?: string | null;
  useCount?: number;
  edited?: boolean;
  editedAt?: string | null;
  /** It may hold restricted content: only a run on a local model is given it. */
  localModelOnly?: boolean;
}

export interface MemoryList {
  records: MemoryRecord[];
}

export function useAgentMemory(agentId: string) {
  return useQuery({
    queryKey: ["agents", agentId, "memory"],
    queryFn: () => api.get<MemoryList>(`/agents/${agentId}/memory`),
    retry: retryUnlessRefused,
  });
}

export function useDeleteAgentMemory(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (recordId: string) =>
      api.delete<void>(`/agents/${agentId}/memory/${encodeURIComponent(recordId)}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["agents", agentId, "memory"] }),
  });
}

const agentMemoryKey = (agentId: string) => ["agents", agentId, "memory"];
const memoryRecordPath = (agentId: string, recordId: string) =>
  `/agents/${encodeURIComponent(agentId)}/memory/${encodeURIComponent(recordId)}`;

/** A person rewords a note (`PATCH /agents/{id}/memory/{rid}`); a learned
 *  lesson worded too long is refused with a 422. */
export function useUpdateAgentMemory(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ recordId, content }: { recordId: string; content: string }) =>
      api.patch<MemoryRecord>(memoryRecordPath(agentId, recordId), { content }),
    onSuccess: () => qc.invalidateQueries({ queryKey: agentMemoryKey(agentId) }),
  });
}

/** Restore an archived note, or decide a proposed lesson. */
export function useAgentMemoryAction(agentId: string, action: "restore" | "accept" | "reject") {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (recordId: string) =>
      api.post<MemoryRecord>(`${memoryRecordPath(agentId, recordId)}/${action}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: agentMemoryKey(agentId) }),
  });
}

export function useDepartmentMemory(departmentId: string) {
  return useQuery({
    queryKey: ["departments", departmentId, "memory"],
    queryFn: () => api.get<MemoryList>(`/departments/${encodeURIComponent(departmentId)}/memory`),
    enabled: !!departmentId,
  });
}

export function useDeleteDepartmentMemory(departmentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (recordId: string) =>
      api.delete<void>(
        `/departments/${encodeURIComponent(departmentId)}/memory/${encodeURIComponent(recordId)}`,
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["departments", departmentId, "memory"] }),
  });
}

/** Releases go with a system's name and target, and its connections say which
 *  systems there are (`data-rights-api.ts`). */
function connectionsChanged(qc: QueryClient) {
  void qc.invalidateQueries({ queryKey: ["data-rights"] });
  return qc.invalidateQueries({ queryKey: keys.mcp });
}

export function useCreateMcpConnection() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      withConfirmedNames((confirmed) =>
        api.post<McpConnection>("/mcp/connections", { ...body, ...confirmed }),
      ),
    onSuccess: () => connectionsChanged(qc),
  });
}

// Re-runs the connection test (spawns/pings the MCP server, discovers tools)
// and returns the updated connection with fresh `connected`/`health`.
export function useTestMcpConnection(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<McpConnection>(`/mcp/connections/${id}/test`),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.mcp }),
  });
}

export function useTestMcpConnectionById() {
  const qc = useQueryClient();
  return useMutation({
    // `credentialId`: test the tool's connection with that login -- the one a
    // setup just chose (the connection holds none of its values).
    mutationFn: (arg: string | { id: string; credentialId?: string | null }) => {
      const { id, credentialId } = typeof arg === "string" ? { id: arg, credentialId: null } : arg;
      const query = credentialId ? `?credentialId=${encodeURIComponent(credentialId)}` : "";
      return api.post<McpConnection>(`/mcp/connections/${id}/test${query}`);
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.mcp }),
  });
}

// The step-by-step "Test connection" log (McpTestLogDrawer): `enabled: false`
// because, unlike every other useQuery in this file, there is no GET this
// could fetch from -- the cache entry it reads is written ONLY by the
// mcp.test.log live patcher (apply-event.ts) as events arrive over the
// tenant's WebSocket. This hook exists purely to re-render on those writes.
export function useMcpTestLog(connectionId: string) {
  return useQuery({
    queryKey: mcpTestLogKey(connectionId),
    queryFn: () => [] as McpTestLogLine[],
    enabled: false,
    initialData: [] as McpTestLogLine[],
  });
}

export function useUpdateMcpConnection(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      withConfirmedNames((confirmed) =>
        api.patch<McpConnection>(`/mcp/connections/${id}`, { ...body, ...confirmed }),
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.mcp }),
  });
}

// Same "id per mutate() call" shape as useTestMcpConnectionById -- a caller
// rendering a LIST of connections (the Capa detail modal's "Connection"
// section, one row per McpConnection) needs one shared mutation object, not
// a fresh hook instance per row's id.
export function useDeleteMcpConnectionById() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/mcp/connections/${id}`),
    onSuccess: () => connectionsChanged(qc),
  });
}

export interface McpLoginDTO {
  id: string;
  name: string;
  credentialId: string;
  departmentId: string | null;
  connected: boolean;
  scopes: string[] | Record<string, string[]>;
  health: Record<string, unknown>;
}

export function useMcpLogins(credentialType?: string) {
  return useQuery({
    queryKey: ["mcp-logins", credentialType ?? "all"],
    queryFn: () =>
      api.get<McpLoginDTO[]>(
        credentialType
          ? `/mcp/logins?credentialType=${encodeURIComponent(credentialType)}`
          : "/mcp/logins",
      ),
  });
}

export function useCreateMcpLogin() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: {
      name: string;
      credentialType: string;
      // Either fieldValues creates a brand-new Credential, or credentialId
      // reuses one that already exists (e.g. one a capa's own setup form
      // created) -- see CreateMcpLoginRequest on the backend.
      fieldValues?: Record<string, unknown>;
      credentialId?: string;
      scopes: string[] | Record<string, string[]>;
      // Only names a newly created credential after the department.
      departmentId?: string;
      // The agent the login is chosen for: it becomes the agent's fixed
      // access for the tool `name` (no extra connection is created).
      agentId?: string;
    }) => api.post<McpLoginDTO>("/mcp/logins", body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["mcp-logins"] });
      qc.invalidateQueries({ queryKey: ["credentials"] });
    },
  });
}

/** An agent `POST /agents/{id}/run` starts for the caller. */
export interface AgentToStartDTO {
  id: string;
  name: string;
  roleTitle: string;
  status: string;
  departmentId: string;
  departmentName: string;
  /** Also a watch of the caller may start it, which takes more than to start it by hand. */
  byWatch: boolean;
}

export function useStartableAgents(enabled: boolean) {
  return useQuery({
    queryKey: ["startable-agents"],
    queryFn: () => api.get<AgentToStartDTO[]>("/agents/startable"),
    enabled,
    gcTime: 0,
    retry: retryUnlessRefused,
  });
}

// Trigger a run. The backend now enqueues a durable run and returns it in the
// `queued` state; poll useRun(runId) for progress.
export function useRunAgent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      agentId,
      task,
      mcpConnectionId,
      thingRefId,
    }: {
      agentId: string;
      task: string;
      mcpConnectionId?: string;
      /** The thing of the company overview the run is about. */
      thingRefId?: string;
    }) => api.post<RunDTO>(`/agents/${agentId}/run`, { task, mcpConnectionId, thingRefId }),
    // Without a connection it fails at once, instead of starting a run later
    // that nobody expects any more.
    networkMode: "always",
    onSuccess: (_d, v) => {
      qc.invalidateQueries({ queryKey: keys.agents });
      qc.invalidateQueries({ queryKey: keys.agent(v.agentId) });
      qc.invalidateQueries({ queryKey: keys.activity });
      qc.invalidateQueries({ queryKey: ["approvals"] });
    },
  });
}

// Track a durable run. WS `run.status` events drive updates to this query's
// cache entry, and the terminal-state agents invalidation (formerly done here
// via refetchInterval) is handled by the live event patcher.
export function useRun(runId: string | null) {
  return useQuery({
    queryKey: ["run", runId],
    queryFn: async ({ client }) => {
      const fresh = await api.get<RunDTO>(`/runs/${encodeURIComponent(runId ?? "")}`);
      // Read after the fetch so fragments that arrived while it was in
      // flight stay in the string.
      const previous = client.getQueryData<RunDTO>(["run", runId]);
      const live = client.getQueryData<RunLiveState>(runLiveStateKey(runId!));
      return mergePolledRun(previous, fresh, live);
    },
    enabled: !!runId,
    // A run the reader may not read (a personal agent's) answers 404, which
    // is final: never asked again, so the caller can say so at once.
    retry: retryUnlessRefused,
    // Live runs only: keeps `updatedAt` fresh enough for the staleness
    // indicator (see the field's comment above) without polling a run
    // that's already finished.
    refetchInterval: (query) => {
      const state = (query.state.data as RunDTO | undefined)?.state;
      return state && !isTerminalRunState(state) ? 20_000 : false;
    },
  });
}

// The tenant's most recently touched runs -- `GET /runs`. The My Work
// activity widget shows a step timeline per run, and the needs-me queue uses
// the state filter to find work parked with nobody's name on it. Nothing else
// lists runs: `activity_event` carries no run id, so the activity feed cannot
// stand in for this.
export function useRuns(opts: { state?: string; limit?: number } = {}) {
  const params = new URLSearchParams();
  if (opts.state) params.set("state", opts.state);
  params.set("limit", String(opts.limit ?? 10));
  const query = params.toString();
  return useQuery({
    queryKey: ["runs", opts.state ?? "all", opts.limit ?? 10],
    queryFn: () => api.get<RunDTO[]>(`/runs?${query}`),
  });
}

/** One row of an agent's run history (GET /agents/{id}/runs). The full run
 *  -- steps, reasoning, tool calls -- is fetched with useRun when a row is
 *  opened. */
export interface RunSummaryDTO {
  id: string;
  agentId: string;
  state: string;
  /** manual | cron | event | webhook | delegation | decision | handoff | chat */
  source: string;
  createdAt: string;
  startedAt: string | null;
  finishedAt: string | null;
  durationMs: number | null;
  steps: number;
  taskExcerpt: string | null;
  outputExcerpt: string | null;
  failureReason: string | null;
  /** The excerpts are left out: see RunDTO.contentHidden. */
  contentHidden?: boolean;
}

// Under the "runs" prefix on purpose: the "run.status" patcher invalidates
// ["runs"] on every transition, so an open history page follows a run that
// starts or finishes without a poll of its own.
export function useAgentRuns(
  agentId: string,
  opts: { limit: number; offset: number; source?: "batch" },
) {
  return useQuery({
    queryKey: ["runs", "agent", agentId, opts.limit, opts.offset, opts.source ?? null],
    queryFn: () =>
      api.get<Page<RunSummaryDTO>>(
        `/agents/${agentId}/runs?limit=${opts.limit}&offset=${opts.offset}` +
          (opts.source ? `&source=${opts.source}` : ""),
      ),
    enabled: !!agentId,
    // A personal agent's runs are its owner's: anybody else gets a final 404
    // (the page header asks for them too).
    retry: retryUnlessRefused,
    // Keep the current page on screen while the next one loads -- but never
    // another agent's page, nor one of the other filter.
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[2] === agentId && previousQuery?.queryKey[5] === (opts.source ?? null)
        ? previous
        : undefined,
  });
}

// How urgently a run state wants the reader's eye: a run that is working beats
// one waiting on a person, which beats one still in the queue.
const ACTIVE_RUN_RANK: Record<string, number> = {
  running: 0,
  waiting_for_input: 1,
  waiting_for_approval: 1,
  queued: 2,
};

/** The most relevant state among an agent's active runs (running before
 *  waiting before queued), or null when none is active. `currentRunId` is the
 *  run this page just started, known before the list has caught up.
 *
 *  Each state is the run's live "run.status" word where one has arrived, laid
 *  over the listed state exactly as useRun does: the list can lag behind it.
 *
 *  `metadataOnly`: a personal agent read by anybody but its owner, whose runs
 *  are a 404 for them. Neither the list nor the run is asked for; the state
 *  is the detail's `currentRunState` for `currentRunId`, followed by its
 *  "run.status" events (metadata, R2). */
export function useAgentActiveRunState(
  agentId: string,
  currentRunId: string | null,
  metadataOnly?: { knownState: string | null },
) {
  const runs = useAgentRuns(metadataOnly ? "" : agentId, { limit: 20, offset: 0 });
  const current = useRun(metadataOnly ? null : currentRunId);
  const listed = (runs.data?.items ?? []).filter((r) => r.agentId === agentId);
  const ids = [...new Set([...(currentRunId ? [currentRunId] : []), ...listed.map((r) => r.id)])];
  // Observers only: the cache entry is written by the "run.status" patcher,
  // never fetched, so the header re-renders when it changes.
  const live = useQueries({
    queries: ids.map((id) => ({
      queryKey: runLiveStateKey(id),
      queryFn: () => Promise.resolve<RunLiveState | null>(null),
      enabled: false,
    })),
  });
  const states = ids.map((id, i) => {
    const fromEvent = (live[i]?.data as RunLiveState | null | undefined)?.state;
    if (fromEvent) return fromEvent;
    if (id === currentRunId && metadataOnly) return metadataOnly.knownState ?? "";
    if (id === currentRunId && current.data) return current.data.state;
    return listed.find((r) => r.id === id)?.state ?? "";
  });
  let best: string | null = null;
  for (const state of states) {
    const rank = ACTIVE_RUN_RANK[state];
    if (rank !== undefined && (best === null || rank < ACTIVE_RUN_RANK[best])) best = state;
  }
  return best;
}

export interface ReportDTO {
  runId: string;
  agentId: string;
  agentName: string;
  createdAt: string;
  renderedComponents: RunComponentDTO[];
}

// Finished runs that rendered at least one component (chart/table/record
// card) -- the "My work" Reports section. Scoped server-side to the
// caller's visible agents, same as /agents itself.
export function useReports(agentId?: string) {
  return useQuery({
    queryKey: ["reports", agentId ?? "all"],
    queryFn: () => api.get<ReportDTO[]>(`/reports${agentId ? `?agentId=${agentId}` : ""}`),
  });
}

// Answer a run suspended in `waiting_for_input`. Operator/admin-gated on the
// backend; on success the run re-enqueues (state flips to `queued`), so the
// invalidation here re-fetches the run and the caller's waiting-for-input UI
// naturally disappears.
export function useAnswerRun(runId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (answer: string) => api.post<RunDTO>(`/runs/${runId}/answer`, { answer }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["run", runId] }),
  });
}

// Cooperative cancel (§7.2, POST /runs/{id}/cancel): records the operator's
// intent, doesn't stop the run synchronously -- a `queued` run is skipped
// before start, a `running` one stops at its next step boundary. The
// returned DTO's `state` may therefore still read "running" right after a
// successful call; invalidating re-fetches it and the live WS patch (or the
// next poll) carries the eventual "interrupted" transition through.
// `force` ("Stopp erzwingen", the same permission) aborts the call in flight
// instead of waiting for the step boundary; `stopping` in the answer says the
// run is still on its way to ending. `via` is the run's `stopVia`: a person's
// own run is stopped through `/stop`, which asks for no `run:control`.
export function useCancelRun(runId: string, via?: RunStopDoor | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars?: { force?: boolean }) =>
      api.post<RunDTO & { stopping?: boolean }>(
        `/runs/${runId}/${via ?? "cancel"}`,
        vars?.force ? { force: true } : {},
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["run", runId] }),
  });
}

export function useDecideApproval() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      approvalId,
      decision,
      reason,
      option,
      arguments: args,
      alwaysAllow,
      asRule,
    }: {
      approvalId: string;
      decision: string;
      // Also make an "always allow" rule from this approval (own write cards only).
      alwaysAllow?: boolean;
      // With alwaysAllow: add it as a visible rule on the agent, where the
      // card offered that (`alwaysAllowAsRule`); otherwise it stays personal.
      asRule?: boolean;
      reason?: string;
      // Which of the agent's proposed options was picked. Free text travels
      // either way, so an operator can choose one, write an instruction, or both.
      option?: string | null;
      // A held call's arguments as the person edited them ("edit, then
      // send"): only its message's text may differ, the server refuses more.
      arguments?: Record<string, unknown>;
    }) =>
      api.post<Approval>(`/approvals/${approvalId}/decision`, {
        decision,
        reason,
        option,
        ...(args ? { arguments: args } : {}),
        ...(alwaysAllow ? { alwaysAllow: true } : {}),
        ...(alwaysAllow && asRule ? { asRule: true } : {}),
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["approvals"] }),
  });
}

/** Answer one parked question, so the agent that asked it can carry on.
 *
 * Not `POST /runs/{id}/answer`: that door is gated on `run:control`, which is in
 * no seat vocabulary, so the person the agent was waiting for was exactly the
 * person who could not reply. This one is gated on `clarification:answer`.
 *
 * The run is invalidated too — answering re-queues it, and an agent-detail page
 * left open would otherwise go on showing `waiting_for_input` forever.
 */
export function useAnswerClarification() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      clarificationId,
      answer,
      answers,
    }: {
      clarificationId: string;
      answer?: string;
      answers?: QuestionAnswers;
    }) =>
      api.post<ClarificationAnswer>(`/clarifications/${clarificationId}/answer`, {
        answer,
        answers,
      }),
    onSuccess: (data) => {
      qc.invalidateQueries({ queryKey: keys.clarifications });
      if (data?.runId) qc.invalidateQueries({ queryKey: ["run", data.runId] });
    },
  });
}

/** Put new work directly on a department's team lead -- the task board's own
 * orchestration entry point, alongside chatting with the Copilot. 409 means
 * the department has no team lead to receive it (see `workspace/tasks.py`). */
export function useCreateTask() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { departmentId: string; instructions: string; title?: string }) =>
      api.post<TaskBoardRow>("/tasks", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["tasks"] }),
  });
}

// ---- §14a cross-department collaboration + §8.6 supervision ----
// Query/mutation hooks over the new backend endpoints. Screens can adopt these
// to replace their mock imports (shape-mapping done at the call site).

export interface HandoffDTO {
  id: string;
  handoffTypeId: string;
  type: string;
  sourceDepartmentId: string;
  targetDepartmentId: string;
  sourceDept: string;
  targetDept: string;
  status: string;
  gate: string;
  payload: Record<string, unknown>;
  createdBy: string;
  createdByName?: string;
  createdAt: string;
  targetTaskId?: string | null;
  /** The reader may not see what it was made from: `payload` is empty. */
  contentHidden?: boolean;
}

export interface HandoffTypeDTO {
  id: string;
  name: string;
  classification: string;
}

export function useHandoffs() {
  return useQuery({ queryKey: ["handoffs"], queryFn: () => api.get<HandoffDTO[]>("/handoffs") });
}

export function useHandoffTypes(enabled = true) {
  return useQuery({
    queryKey: ["handoff-types"],
    queryFn: () => api.get<HandoffTypeDTO[]>("/handoff-types"),
    enabled,
  });
}

export function useCreateHandoff() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: {
      handoffTypeId: string;
      sourceDepartmentId: string;
      targetDepartmentId: string;
      payload: Record<string, unknown>;
      gate?: string;
    }) => api.post<HandoffDTO>("/handoffs", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["handoffs"] }),
  });
}

export function useHandoffAction() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      action,
      targetTaskId,
    }: {
      id: string;
      action: "accept" | "reject" | "complete";
      targetTaskId?: string;
    }) =>
      api.post<HandoffDTO>(
        `/handoffs/${id}/${action}`,
        action === "accept" ? { targetTaskId } : undefined,
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["handoffs"] }),
  });
}

/** Delete a handoff type nothing uses. A type handoffs were made with, or that a
 *  binding or a live flow names, is refused with a 409 saying which. */
export function useDeleteHandoffType() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/handoff-types/${encodeURIComponent(id)}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["handoff-types"] }),
  });
}

export interface BindingDTO {
  id: string;
  eventType: string;
  handoffTypeId: string;
  sourceDepartmentId: string;
  targetDepartmentId: string;
}

export function useContractBindings(enabled = true) {
  return useQuery({
    queryKey: ["contract-bindings"],
    queryFn: () => api.get<BindingDTO[]>("/contract-bindings"),
    enabled,
  });
}

export function useDeleteContractBinding() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/contract-bindings/${encodeURIComponent(id)}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["contract-bindings"] }),
  });
}

export function useEmitEvent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      departmentId,
      eventType,
      payload,
    }: {
      departmentId: string;
      eventType: string;
      payload: Record<string, unknown>;
    }) =>
      api.post<{ handoffs: string[] }>(`/departments/${encodeURIComponent(departmentId)}/emit`, {
        eventType,
        payload,
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["handoffs"] }),
  });
}

export type FlowStageKind = "handoff" | "agent" | "approval" | "for_each";
export type FlowStageStatus =
  | "pending"
  | "running"
  | "waiting"
  | "completed"
  | "failed"
  | "approved"
  | "rejected"
  | "skipped";
export type FlowRunStatus =
  | "running"
  | "completed"
  | "failed"
  | "rejected"
  | "cancelled"
  | "suspended";

/** Why a stage's run ended without a result (backend `failure_of`). */
export interface FlowStageFailure {
  code: string;
  /** `answer_budget`: the answer budget the run had, in tokens. */
  tokens?: number;
}

/** One stage of a run (backend `FlowStageDTO`): what the spec says of it and
 *  how far it got. */
export interface FlowStageDTO {
  id: string;
  kind: FlowStageKind;
  status: FlowStageStatus;
  /** The stage's readable name from the spec; the id is shown without one. */
  title?: string | null;
  /** An agent stage's agent: its run's live log lives under it. */
  agentId: string | null;
  /** A handoff stage's gate: `approval` holds it for a decision in My work. */
  gate: "auto" | "approval" | null;
  /** An agent stage's result fields, once its run handed them back. */
  result: Record<string, unknown> | null;
  runId: string | null;
  approvalId: string | null;
  handoffId: string | null;
  error: string | null;
  /** Why an agent stage's run ended without a result, as a code to word
   *  (`stageFailureText`); absent when `error` is all there is to say. */
  failure?: FlowStageFailure | null;
  after: string | string[] | null;
  afterAll: string[] | null;
  condition: string | null;
  firedAt: string | null;
  /** An approval stage's closed card: how it closed, who decided (a display
   *  name; null for an expiry), when, and the decider's note. */
  decision: "approved" | "rejected" | "expired" | null;
  decidedBy: string | null;
  decidedAt: string | null;
  decisionNote: string | null;
  /** An agent or for-each stage's retries and time limit in minutes (per
   *  attempt, per item), and for a fired agent stage the attempt it is on. */
  retries?: number | null;
  timeoutMinutes?: number | null;
  /** A for-each stage's tokens per item: its batch's cap is this times its
   *  items. */
  maxTokensPerItem?: number | null;
  attempt?: number | null;
  /** Why the previous attempt failed, once a retry started. */
  lastAttemptError?: string | null;
  lastAttemptFailure?: FlowStageFailure | null;
  /** A for-each stage's batch once created, and its counts: live while the
   *  stage runs, from its result once settled. */
  batchId?: string | null;
  done?: number | null;
  failed?: number | null;
  total?: number | null;
  /** A settled for-each stage's first rows (`{item, result, status, error}`)
   *  and whether rows or text were left out (the export has them all). */
  rows?: FlowTableRow[] | null;
  truncated?: boolean | null;
  itemsCount?: number | null;
  batchStatus?: string | null;
  /** Why the batch is paused, only while it is (`agent_paused`, ...). */
  pausedReason?: string | null;
  /** The reader may open the batch in the agent's Batch tab. */
  canOpenBatch?: boolean | null;
  /** For an approval stage waiting on its card: the reader may see that
   *  card, so open it in My work. */
  canOpenCard?: boolean | null;
  /** The round the stage is in (1 until a repeat sent the run back over it),
   *  and inside a repeat's round set the most rounds it can have (the rule's
   *  `max` + 1); null outside every round set. */
  round?: number;
  maxRounds?: number | null;
  /** The stage's own repeat rule, if it has one. */
  repeat?: FlowStageRepeatDTO | null;
  /** The stage's earlier rounds, oldest first. */
  history?: FlowStageRoundDTO[];
  /** The stage ran an agent of a department the reader cannot see: only its
   *  status (and what the spec says of it) is sent, never its result, table,
   *  error, attempts or earlier rounds. */
  hidden?: boolean;
}

/** A stage's repeat rule: on `when` the run goes back to `backTo`, at most
 *  `max` times. */
export interface FlowStageRepeatDTO {
  backTo: string;
  when: string;
  max: number;
}

/** An earlier round of a stage, as it ended when the run went back. `reason`
 *  is why it sent the run back: an error, or an approval's note only for a
 *  reader who may see the card (like the `decision*` fields). */
export interface FlowStageRoundDTO {
  round: number;
  status: FlowStageStatus | null;
  result: Record<string, unknown> | null;
  error: string | null;
  runId: string | null;
  approvalId: string | null;
  batchId: string | null;
  handoffId: string | null;
  at: string | null;
  reason: string | null;
  decision: "approved" | "rejected" | "expired" | null;
  decidedBy: string | null;
  decidedAt: string | null;
  decisionNote: string | null;
}

/** One row of a for-each stage's table: the item (a text, or an object of
 *  fields), the agent's result, and how the row ended. */
export interface FlowTableRow {
  item: unknown;
  result: Record<string, unknown> | null;
  status: string;
  error: string | null;
}

export interface FlowRunDTO {
  id: string;
  flowVersionId: string;
  flowId: string;
  status: FlowRunStatus;
  currentStages: unknown[];
  /** The start data and what the stages wrote; reserved `__` keys hidden. */
  context: Record<string, unknown>;
  triggerEvent?: string | null;
  startedBy?: string | null;
  /** The trigger that started the run; null for one started by hand or
   *  through the API. */
  startedByTriggerId?: string | null;
  /** What that trigger is; null when it was removed since. */
  startedByTrigger?: {
    id: string;
    kind: string;
    name: string | null;
    eventSource: string | null;
    eventType: string | null;
  } | null;
  /** Every stage of the run's spec, in spec order. */
  stages: FlowStageDTO[];
  /** The repeats that sent the run back, by the stage with the rule: its
   *  round and the most rounds (as a stage's `maxRounds`). */
  rounds?: Record<string, { round: number; maxRounds: number }>;
  /** The flow's saved stage positions (`flow.layout`), by stage id. */
  layout?: FlowLayout | null;
  /** Whether the reader may cancel this run: the server judges it by the
   *  run's own version's department, which a later move leaves behind. */
  mayCancel?: boolean;
}

/** Saved stage positions by stage id (`flow.layout`); null until saved. */
export type FlowLayout = Record<string, { x: number; y: number }>;

export interface FlowListDTO {
  id: string;
  name: string;
  semver: string;
  /** The current version: what starting a run starts. */
  versionId: string;
  spec: Record<string, unknown>;
  runCount: number;
  /** How many versions the flow has (the editor's version bump reads it). */
  versionCount?: number;
  /** Saved stage positions by stage id; null until saved. */
  layout?: FlowLayout | null;
  /** Whether the reader may manage this flow -- edit and publish it, lay it
   *  out, archive it, cancel its runs and set up its triggers: `flow:manage`
   *  tenant-wide, or the flow toggle on a seat in the flow's department. */
  mayManage?: boolean;
  /** Whether the reader may set up this flow's triggers: tenant-wide it needs
   *  `trigger:manage` as well as `flow:manage`; the seat toggle covers both. */
  mayManageTriggers?: boolean;
}

export function useFlows() {
  return useQuery({ queryKey: ["flows"], queryFn: () => api.get<FlowListDTO[]>("/flows") });
}

/** Poll every 5 s while a run is still going, so its stages move on the
 *  page; nothing to poll once every run has ended. */
export function flowRunsRefetchInterval(runs: FlowRunDTO[] | undefined): number | false {
  return runs?.some((r) => r.status === "running") ? 5000 : false;
}

const FLOW_RUNS_PAGE = 50;

const flowRunsKey = (flowId: string | null) => ["flow-runs", flowId ?? ""] as const;

/** A flow's runs, the newest first, a page at a time. `data` is every loaded
 *  page together; a page that is not full is the last one. A refetch asks for
 *  the first page, where new runs come in, and for those with a running run:
 *  the others stay as they are unless something says the runs have changed. */
export function useFlowRuns(flowId: string | null) {
  const qc = useQueryClient();
  return useInfiniteQuery({
    queryKey: flowRunsKey(flowId),
    queryFn: ({ pageParam }) => {
      const kept = qc.getQueryState<InfiniteData<FlowRunDTO[]>>(flowRunsKey(flowId));
      const page = kept?.data?.pages[kept.data.pageParams.indexOf(pageParam)];
      if (pageParam && page && !kept?.isInvalidated && !flowRunsRefetchInterval(page)) return page;
      const params = new URLSearchParams({ flowId: flowId ?? "", limit: String(FLOW_RUNS_PAGE) });
      if (pageParam) params.set("before", pageParam);
      return api.get<FlowRunDTO[]>(`/flow-runs?${params}`);
    },
    initialPageParam: null as string | null,
    getNextPageParam: (page) => (page.length < FLOW_RUNS_PAGE ? null : page[page.length - 1].id),
    select: (data) => data.pages.flat(),
    enabled: !!flowId,
    refetchInterval: (q) => flowRunsRefetchInterval(q.state.data?.pages.flat()),
  });
}

/** Save where the canvas draws a flow's stages (`PUT /flows/{id}/layout`).
 *  Creates no version; the server keeps only the current version's stages.
 *  The flows list takes the saved layout as is: a refetch would only bring
 *  the same back. */
export function useSaveFlowLayout() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ flowId, layout }: { flowId: string; layout: FlowLayout }) =>
      api.put<{ layout: FlowLayout }>(`/flows/${encodeURIComponent(flowId)}/layout`, { layout }),
    onSuccess: (saved, { flowId }) =>
      qc.setQueryData<FlowListDTO[]>(["flows"], (flows) =>
        flows?.map((f) => (f.id === flowId ? { ...f, layout: saved.layout } : f)),
      ),
  });
}

/** Archive a flow: hidden from the list and no new runs; its runs stay. */
export function useArchiveFlow() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (flowId: string) =>
      api.post<{ id: string; name: string; archived: boolean }>(
        `/flows/${encodeURIComponent(flowId)}/archive`,
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["flows"] }),
  });
}

/** Cancel a running flow run: its open handoffs are rejected and the agent
 *  runs working them cancelled. */
export function useCancelFlowRun() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (runId: string) =>
      api.post<FlowRunDTO>(`/flow-runs/${encodeURIComponent(runId)}/cancel`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["flow-runs"] });
      qc.invalidateQueries({ queryKey: ["flow-run"] });
      qc.invalidateQueries({ queryKey: ["handoffs"] });
    },
  });
}

// --- Cost / usage (§ token accounting) ------------------------------------
// Real recorded token usage aggregated from TokenUsageRecord. `providerCostMicros`
// is the provider's billed cost in USD micros (1e6 micros = 1 USD).
export interface UsageDTO {
  group: string;
  tokensIn: number;
  tokensOut: number;
  providerCostMicros: number;
  savedTokensIn: number;
  savedTokensOut: number;
  savedCostMicros: number;
  /** The parts of tokensIn read from / written to the provider's prompt cache. */
  cacheReadTokens: number;
  cacheWriteTokens: number;
  /** Tokens (in + out) of models with no price, which providerCostMicros leaves
   *  out, and those models as "provider/model". */
  unpricedTokens?: number;
  unpricedModels?: string[];
  /** The group's display name (agent or department) and, for an agent row, its
   *  department. Set even for a member's personal agent, which the admin's
   *  agent and department lists leave out (its name stays visible, R2). */
  name?: string | null;
  departmentId?: string | null;
  departmentName?: string | null;
}

/** `month` is the current calendar month on the organisation's clock. */
export type UsagePeriod = "month" | "all";

export function useUsage(
  groupBy: "department" | "agent" | "provider" = "department",
  period: UsagePeriod = "month",
) {
  return useQuery({
    queryKey: ["usage", groupBy, period],
    queryFn: () => api.get<UsageDTO[]>(`/usage?group_by=${groupBy}&period=${period}`),
  });
}

export type UsageRange = "24h" | "7d" | "30d";

/** One stacked series of GET /usage/timeseries: a member, everyone beyond
 *  the top ten (`others`), or usage no person is attached to (`none`). */
export interface UsageSeriesDTO {
  key: string;
  memberId: string | null;
  /** Display name, else the email (only for `member:view` holders); null otherwise. */
  name: string | null;
  total: number;
  /** points[i] belongs to buckets[i]. */
  points: number[];
}

export interface UsageTimeseriesDTO {
  range: UsageRange;
  bucket: "hour" | "day";
  /** Organisation time zone the bucket boundaries are cut in. */
  timezone: string;
  /** ISO start of each bucket; the count varies across a DST switch. */
  buckets: string[];
  series: UsageSeriesDTO[];
}

export function useUsageTimeseries(range: UsageRange) {
  return useQuery({
    queryKey: ["usage-timeseries", range],
    queryFn: () => api.get<UsageTimeseriesDTO>(`/usage/timeseries?range=${range}`),
    // Switching the range keeps the previous chart up until the new one lands.
    placeholderData: keepPreviousData,
  });
}

export interface BudgetDTO {
  id: string;
  departmentId: string | null;
  softLimitTokens: number | null;
  hardLimitTokens: number | null;
  dollarBudgetUsd: number | null;
  dollarReferenceProvider: string | null;
  dollarReferenceModel: string | null;
}

export interface BudgetStatusDTO {
  scope: "tenant" | "department";
  departmentId: string | null;
  softLimitTokens: number | null;
  hardLimitTokens: number | null;
  currentTokens: number;
  softExceeded: boolean;
  hardExceeded: boolean;
}

export function useBudgets() {
  return useQuery({ queryKey: ["budgets"], queryFn: () => api.get<BudgetDTO[]>("/budgets") });
}

export function useBudgetStatus(departmentId: string | null, options?: { enabled?: boolean }) {
  return useQuery({
    queryKey: ["budget-status", departmentId ?? "tenant"],
    queryFn: () =>
      api.get<BudgetStatusDTO>(
        departmentId ? `/budgets/status?department_id=${departmentId}` : "/budgets/status",
      ),
    enabled: options?.enabled ?? true,
  });
}

export function useSetBudget() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      departmentId,
      softLimitTokens,
      hardLimitTokens,
      dollarBudgetUsd,
    }: {
      departmentId: string | null;
      softLimitTokens?: number | null;
      hardLimitTokens?: number | null;
      dollarBudgetUsd?: number;
    }) =>
      api.put<BudgetDTO>("/budgets", {
        departmentId,
        softLimitTokens,
        hardLimitTokens,
        dollarBudgetUsd,
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["budgets"] });
      qc.invalidateQueries({ queryKey: ["budget-status"] });
    },
  });
}

// --- Department-frame contracts: emits + intakes (§14a.2) -----------------
export interface ContractFieldDTO {
  name: string;
  type: string;
  required: boolean;
  example?: string | number | null;
}
export interface IntakeDTO {
  id: string;
  type: string;
  route: string;
  gate: string;
  fields: ContractFieldDTO[];
}
export interface DepartmentContractsDTO {
  emits: string[];
  intakes: IntakeDTO[];
}

export function useDepartmentContracts(departmentId: string) {
  return useQuery({
    queryKey: ["department-contracts", departmentId],
    queryFn: () =>
      api.get<DepartmentContractsDTO>(`/departments/${encodeURIComponent(departmentId)}/contracts`),
    enabled: !!departmentId,
  });
}

export function useSetDepartmentContracts(departmentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: DepartmentContractsDTO) =>
      api.put<DepartmentContractsDTO>(
        `/departments/${encodeURIComponent(departmentId)}/contracts`,
        body,
      ),
    onSuccess: (data) => {
      qc.setQueryData(["department-contracts", departmentId], data);
    },
  });
}

export interface FlowVersionDTO {
  id: string;
  flowId: string;
  name: string;
  semver: string;
  /** The Copilot draft's triggers this publish created, switched off. */
  copilotTriggers?: {
    index: number;
    name: string | null;
    status: string | null;
    reason: string | null;
    message?: string | null;
  }[];
}

/** Publish a flow version, with where its stages sit. The flows list is
 *  refetched before this resolves, so the new version is there to open. */
export function usePublishFlow() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      spec,
      layout,
      flowId,
      copilotDraftId,
    }: {
      spec: Record<string, unknown>;
      layout?: FlowLayout;
      /** The Copilot draft this publishes: its first publish creates the
       *  triggers it waits with, switched off. */
      copilotDraftId?: string;
      /** The flow a new version goes onto. A flow is not always named after
       *  its spec id (seeded and plugin flows carry a display name), so
       *  without it the server would make another flow named after the id. */
      flowId?: string;
    }) =>
      api.post<FlowVersionDTO>("/flows", {
        spec,
        ...(layout ? { layout } : {}),
        ...(flowId ? { flowId } : {}),
        ...(copilotDraftId ? { copilotDraftId } : {}),
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["flows"] }),
  });
}

export function useStartFlow() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ versionId, context }: { versionId: string; context: Record<string, unknown> }) =>
      api.post<FlowRunDTO>(`/flow-versions/${versionId}/start`, { context }),
    onSuccess: (run) => {
      // Show the new run at once; the refetch then brings the list up to date.
      qc.setQueryData<InfiniteData<FlowRunDTO[], string | null>>(
        flowRunsKey(run.flowId),
        (list) => {
          const [first = [], ...older] = list?.pages ?? [];
          return {
            pages: [[run, ...first.filter((r) => r.id !== run.id)], ...older],
            pageParams: list?.pageParams ?? [null],
          };
        },
      );
      qc.invalidateQueries({ queryKey: ["flow-runs"] });
      qc.invalidateQueries({ queryKey: ["flows"] });
    },
  });
}

export function useFlowRun(runId: string | null) {
  return useQuery({
    queryKey: ["flow-run", runId],
    queryFn: () => api.get<FlowRunDTO>(`/flow-runs/${encodeURIComponent(runId ?? "")}`),
    enabled: !!runId,
    refetchInterval: (q) => flowRunsRefetchInterval(q.state.data && [q.state.data]),
  });
}

export interface SupervisionPolicyDTO {
  id: string;
  departmentId: string;
  allowedInterventions: string[];
}

export interface InterventionDTO {
  id: string;
  supervisedAgentId: string;
  taskId: string;
  kind: string;
  outcome?: string | null;
}

export function useSupervisionPolicies() {
  return useQuery({
    queryKey: ["supervision-policies"],
    queryFn: () => api.get<SupervisionPolicyDTO[]>("/supervision/policies"),
  });
}

export function useSupervisionInterventions() {
  return useQuery({
    queryKey: ["supervision-interventions"],
    queryFn: () => api.get<InterventionDTO[]>("/supervision/interventions"),
  });
}

export interface AgentSupervisorDTO {
  supervisedAgentId: string;
  supervisorAgentId?: string | null;
  policyId?: string | null;
  driftGuard: boolean;
}

export function useAgentSupervisor(agentId: string) {
  return useQuery({
    queryKey: ["agent-supervisor", agentId],
    queryFn: () => api.get<AgentSupervisorDTO>(`/agents/${agentId}/supervisor`),
    enabled: !!agentId,
  });
}

export function useSetAgentSupervisor() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      agentId,
      supervisorAgentId,
      driftGuard,
    }: {
      agentId: string;
      supervisorAgentId: string | null;
      driftGuard: boolean;
    }) =>
      api.put<AgentSupervisorDTO>(`/agents/${agentId}/supervisor`, {
        supervisorAgentId,
        driftGuard,
      }),
    onSuccess: (_d, v) => qc.invalidateQueries({ queryKey: ["agent-supervisor", v.agentId] }),
  });
}

export interface TriggerDTO {
  id: string;
  agentId: string;
  kind: "cron" | "event" | "webhook";
  taskText: string;
  enabled: boolean;
  cronExpression: string | null;
  //: The IANA zone the cron expression is read in; null = UTC (saved before
  //: triggers carried a zone).
  timezone?: string | null;
  nextRunAt: string | null;
  lastRunAt: string | null;
  eventSource: string | null;
  eventType: string | null;
  //: kind='webhook' only -- the full POST /webhooks/{token} URL. Not
  //: one-time-reveal: fetched fresh on every GET /agents/{id}/triggers, so
  //: an operator can always come back and re-copy it.
  webhookUrl: string | null;
  //: The member who saved the schedule, and whether its runs act as that
  //: person (their personal accounts) rather than as nobody.
  createdByMemberId: string | null;
  createdByName: string | null;
  actsForCreator: boolean;
  //: kind='webhook' only: it delivers what people outside wrote, so its runs
  //: answer to an outsider instead of running as automatic work.
  carriesMessages?: boolean;
  //: Set for its creator only: the agent changed since they last saved the
  //: trigger, so its runs no longer use their own accounts until they save
  //: it again.
  needsConfirmation: boolean;
  //: Its agent is in a department with an owner: what changed is confirmed
  //: on the owner's confirmation card (profile), never by saving the
  //: trigger again.
  ownerConfirms?: boolean;
  //: A polled event's trigger: the organisation login it listens on (the
  //: agent's fixed login for the event's tools) and its declared settings.
  eventTargetCredentialId?: string | null;
  //: The same when that login is an OAuth connection (never both).
  eventTargetOauthConnectionId?: string | null;
  eventConfig?: Record<string, TriggerSettingValue>;
  //: An event trigger's "Only start if ..." text, checked on each event's
  //: summary before the run starts; null for none.
  precondition?: string | null;
  //: What a person calls it, to tell several triggers on one event apart.
  name?: string | null;
  //: How polling goes; null for every trigger that is not on a polled event.
  pollStatus?: TriggerPollStatus | null;
  //: Why the system switched it off, e.g. "event_target_changed".
  lastSkipReason?: string | null;
}

export interface TriggerPollStatus {
  lastPolledAt: string | null;
  lastOkAt: string | null;
  lastError: string | null;
  lastErrorAt: string | null;
  //: Why the source last left an event out (its loop protection, say), and when.
  lastSkipped?: string | null;
  lastSkippedAt?: string | null;
}

/** The skip reason of a polled trigger the agent's login changed under. */
export const EVENT_TARGET_CHANGED = "event_target_changed";
/** `lastSkipReason` of a polled trigger a hire created switched off because
 *  its settings were not enough to listen with yet. */
export const SETTINGS_INCOMPLETE = "settings_incomplete";
/** A polled trigger held until the department's owner confirms the change. */
export const NEEDS_CONFIRMATION = "needs_confirmation";

/** What a trigger setting holds, by its kind: a string (text, select), a
 *  boolean, or a list of strings. */
export type TriggerSettingValue = string | boolean | string[];

export interface TriggerEventConfigOption {
  value: string;
  label: string;
  labelTranslations?: Record<string, string>;
}

/** A setting a trigger on an event takes, as its capa declares it. */
export interface TriggerEventConfigField {
  key: string;
  label: string;
  labelTranslations: Record<string, string>;
  kind: "text" | "boolean" | "select" | "list";
  //: As the capa writes it: "true"/"false" for a boolean, comma separated
  //: for a list.
  default: string;
  //: Filled from this key of the login's connection setup when left empty.
  defaultFrom: string;
  help?: string;
  helpTranslations?: Record<string, string>;
  required?: boolean;
  //: The static choices of a select or a list.
  options?: TriggerEventConfigOption[];
  //: Set when the choices come from the connection (useTriggerSettingOptions).
  optionsFrom?: string;
  //: A list's size limit; 0 for every other kind.
  maxItems?: number;
}

/** An event a trigger may listen on (GET /trigger-events). */
export interface TriggerEventDTO {
  source: string;
  type: string;
  label: string;
  labelTranslations: Record<string, string>;
  description: string;
  descriptionTranslations: Record<string, string>;
  //: Core polls an outside system for it: the trigger editor gives it a tab.
  polled: boolean;
  //: Pushed to the capa's webhook (polled is true too): a status line
  //: speaks of messages arriving, not of checks.
  pushed?: boolean;
  //: The tool whose fixed login a polled event listens on.
  toolKey: string | null;
  config: TriggerEventConfigField[];
  //: The trigger editor's name for its tab ("On new email"); `label` when empty.
  editorLabel: string;
  editorLabelTranslations: Record<string, string>;
  //: The capa's display name, to tell two equal tab names apart.
  sourceLabel: string;
  sourceLabelTranslations: Record<string, string>;
  //: The task text the editor suggests for a new trigger on it.
  taskDefault?: string;
  taskDefaultTranslations?: Record<string, string>;
  //: Only a flow's trigger listens on it (an agent run or flow finishing).
  flowOnly?: boolean;
}

/** A login a trigger's choices are read through before its agent exists:
 *  the caller's own, or an organisation login enabled for the department. */
export interface TriggerSettingsLogin {
  credentialId: string;
  departmentId?: string;
}

export interface TriggerSettingOptions {
  options: { value: string; label: string }[];
  //: False: they could not be read; the editor takes a typed value.
  available: boolean;
  truncated: boolean;
}

/** The choices of a trigger setting that come from the connection, read
 *  through the agent's fixed login. Never retried: a failure means "type it". */
export function useTriggerSettingOptions(
  agentId: string | undefined,
  event: { source: string; type: string },
  key: string,
  enabled: boolean,
  /** Without an agent (the hire wizard): the login chosen for the capa. */
  login?: TriggerSettingsLogin,
  /** A flow's trigger: read through the flow (`agentId` is the listening
   *  agent), for whoever may change the flow's triggers. */
  flowId?: string,
) {
  const path = `trigger-events/${encodeURIComponent(event.source)}/${encodeURIComponent(event.type)}/options/${encodeURIComponent(key)}`;
  const query = new URLSearchParams(
    login
      ? {
          credentialId: login.credentialId,
          ...(login.departmentId ? { departmentId: login.departmentId } : {}),
        }
      : {},
  ).toString();
  return useQuery({
    queryKey: [
      "trigger-setting-options",
      flowId,
      agentId ?? login?.credentialId,
      login?.departmentId,
      event.source,
      event.type,
      key,
    ],
    queryFn: () =>
      api.get<TriggerSettingOptions>(
        agentId && flowId
          ? `/flows/${encodeURIComponent(flowId)}/trigger-listeners/${agentId}/${path}`
          : agentId
            ? `/agents/${agentId}/${path}`
            : `/${path}?${query}`,
      ),
    enabled: enabled && (!!agentId || !!login),
    staleTime: 60_000,
    retry: false,
  });
}

export function useTriggerEvents() {
  return useQuery({
    queryKey: ["trigger-events"],
    queryFn: () => api.get<TriggerEventDTO[]>("/trigger-events"),
    staleTime: 60_000,
  });
}

export function useAgentTriggers(agentId: string) {
  return useQuery({
    queryKey: ["agent-triggers", agentId],
    queryFn: () => api.get<TriggerDTO[]>(`/agents/${agentId}/triggers`),
    enabled: !!agentId,
  });
}

export function useCreateAgentTrigger() {
  const qc = useQueryClient();
  return useMutation({
    mutationKey: CREATE_TRIGGER,
    mutationFn: ({
      agentId,
      taskText,
      kind = "cron",
      cronExpression,
      timezone,
      eventSource,
      eventType,
      eventConfig,
      name,
      precondition,
    }: {
      agentId: string;
      taskText: string;
      name?: string;
      //: kind "event": only start a run if this holds for the event.
      precondition?: string;
      //: "webhook" needs no cronExpression -- the token is generated
      //: server-side (agent tool login selection design's own "never
      //: client-supplied" rule applies here too: an unguessable value must
      //: not be something the caller could have picked).
      kind?: "cron" | "webhook" | "event";
      cronExpression?: string;
      //: The zone the cron is read in; the server uses the organisation's
      //: when it is left out.
      timezone?: string;
      //: kind "event". A polled event listens on the agent's fixed login,
      //: which the server fills in.
      eventSource?: string;
      eventType?: string;
      eventConfig?: Record<string, TriggerSettingValue>;
    }) =>
      api.post<TriggerDTO>(`/agents/${agentId}/triggers`, {
        kind,
        taskText,
        cronExpression,
        timezone,
        eventSource,
        eventType,
        eventConfig,
        name,
        precondition,
      }),
    onSuccess: (_d, v) => qc.invalidateQueries({ queryKey: ["agent-triggers", v.agentId] }),
  });
}

export function useUpdateAgentTrigger() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      agentId,
      triggerId,
      cronExpression,
      timezone,
      taskText,
      actsForCreator,
      carriesMessages,
      enabled,
      eventConfig,
      eventTargetCredentialId,
      eventTargetOauthConnectionId,
      name,
      precondition,
    }: {
      agentId: string;
      triggerId: string;
      //: A new name; "" removes it, left out keeps it.
      name?: string;
      //: An event trigger's new precondition; "" removes it, left out keeps it.
      precondition?: string;
      cronExpression?: string;
      //: A new zone for the schedule; left out keeps the one it has.
      timezone?: string;
      //: A new task for the runs this trigger starts; left out keeps the one
      //: it has. Changing it changes what runs, so the trigger's ownership
      //: moves to whoever saved it (see `_changes_what_runs`).
      taskText?: string;
      //: Only the trigger's creator may switch this on (webhook/event).
      actsForCreator?: boolean;
      //: A webhook only (`TriggerDTO.carriesMessages`).
      carriesMessages?: boolean;
      enabled?: boolean;
      //: A polled event's settings, and the agent's current fixed login to
      //: listen on; a change to either starts from what is there now.
      eventConfig?: Record<string, TriggerSettingValue>;
      eventTargetCredentialId?: string;
      eventTargetOauthConnectionId?: string;
    }) =>
      api.patch<TriggerDTO>(`/triggers/${triggerId}`, {
        cronExpression,
        timezone,
        taskText,
        actsForCreator,
        carriesMessages,
        enabled,
        eventConfig,
        eventTargetCredentialId,
        eventTargetOauthConnectionId,
        name,
        precondition,
      }),
    onSuccess: (_d, v) => qc.invalidateQueries({ queryKey: ["agent-triggers", v.agentId] }),
  });
}

export function useDeleteAgentTrigger() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ triggerId }: { agentId: string; triggerId: string }) =>
      api.delete<void>(`/triggers/${triggerId}`),
    onSuccess: (_d, v) => qc.invalidateQueries({ queryKey: ["agent-triggers", v.agentId] }),
  });
}

// ---- Plugins on disk (§13) --------------------------------------------------
// Discovery is installation-wide; installation is per tenant, so `installed`
// here always means "installed for the tenant this token belongs to".

export interface DiscoveredCapa {
  pluginId: string;
  name: string;
  // Manifest.label -- a human-readable display name ("GitHub" instead of
  // "github_mcp"). Null when the manifest sets none; callers fall back to
  // `name`.
  label?: string | null;
  version: string;
  type: string;
  trust: string;
  summary: string;
  summaryTranslations: Record<string, string>;
  valid: boolean;
  error?: string | null;
  installed: boolean;
  installedVersion?: string | null;
  databaseId?: string | null;
  installationStatus?: string | null;
  // Who installed or enabled it as a side effect of "System verbinden"
  // (display name), or null when an administrator did it here.
  installedOnConnectBy?: string | null;
  // Why installationStatus === "disabled", or null otherwise. "plugin update
  // pending consent" (a Capa's own two-step Update flow) is a normal,
  // temporary state right after clicking Update -- see isArchivedInstall.
  disabledReason?: string | null;
  permissions: string[];
  // The subset of `permissions` Enable must not grant: each waits for its own
  // consent step (POST /capas/{id}/grant). See `enablePermissions`.
  deferredPermissions?: string[];
  capabilities: string[];
  surfaces: string[];
  setup?: PluginSetupSpec | null;
  // A capa-contributed row for a PERSONAL setting (distinct from `setup`
  // above, an admin's one-time config) -- see PersonalSettingsSpec's
  // docstring (backend/src/oc8/capas/manifest.py). `location` names WHERE it
  // renders; today only "approval_channels" (Profile page) is a real
  // listener.
  personalSettings?: {
    label: string;
    location: string;
    // Present only when the capa's `i18n/<locale>.po` catalogs have a
    // translation for `label` -- see capa-i18n's resolver
    // (backend/src/oc8/capas/i18n.py). Absent locales fall back to `label`.
    translations?: { label?: Record<string, string> };
  } | null;
}

export interface PluginSetupField {
  key: string;
  label: string;
  kind: "text" | "url" | "password" | "department" | "credential" | "select";
  required: boolean;
  default: string;
  placeholder: string;
  help: string;
  // Only present (and only meaningful) when kind === "credential": names
  // which credential_types entry this field resolves to (e.g.
  // "telegram_bot"). This whole `setup` object is passed through from the
  // plugin manifest as a raw dict (see DiscoveredPluginDTO.setup on the
  // backend), not through a CamelModel, so -- like `submit_label` below --
  // it keeps the backend's snake_case key rather than being camelCased.
  credential_type?: string;
  // Only present (and only meaningful) when kind === "select": the fixed
  // choices, in order. Same snake_case-passthrough reasoning as above.
  options?: string[];
  // The text shown for an option instead of its raw value.
  option_labels?: Record<string, string>;
  // Shown only while the select field `field` holds one of `any_of`.
  shown_when?: { field: string; any_of: string[] } | null;
}

/** What the setup form provisioned besides the tool connection: the app login
 *  (`oauth_provision`). Public certificate details only, never a secret. */
export interface AppLogin {
  id: string;
  provider: string;
  accountLabel: string;
  status: string;
  grantType: string;
  certificatePem?: string | null;
  certificateThumbprint?: string | null;
  certificateThumbprintS256?: string | null;
  certificateExpiresAt?: string | null;
}

export interface PluginSetupSpec {
  title: string;
  description: string;
  submit_label: string;
  fields: PluginSetupField[];
  // Absent for a plugin with nothing to connect over MCP (an approval
  // channel just needs its values stored and, if it declared one, proven by
  // a server-side check) -- see capa-setup-dialog.tsx's submit().
  mcp?: Record<string, unknown>;
  // Present when submitting the form also provisions an app login at a
  // provider core knows (`oauth_provision` in the manifest).
  oauth_provision?: { provider: string } | null;
  // Sibling translations map keyed the same snake_case way as the rest of
  // this raw-dict-passthrough object (see credential_type/options above) --
  // populated by capa-i18n's resolver when the capa's `i18n/<locale>.po`
  // catalogs have a match. Absent keys/locales fall back to the source text.
  translations?: {
    title?: Record<string, string>;
    description?: Record<string, string>;
    submit_label?: Record<string, string>;
    fields?: Record<
      string,
      {
        label?: Record<string, string>;
        help?: Record<string, string>;
        /** Per option: locale -> text. */
        option_labels?: Record<string, Record<string, string>>;
      }
    >;
  };
}

// Only installed Capas have a Plugin row (a database id) to fetch an icon
// for -- a not-yet-installed Capa Store entry always falls back to its
// type's generic icon on the caller's side. `staleTime: Infinity` because a
// plugin's own declared icon never changes without a redeploy; the object
// URL this creates is intentionally never revoked -- it's cheap, reused for
// the query's lifetime, and this page never renders enough Capas for that
// to matter.
export function useCapaIcon(pluginId: string | null | undefined) {
  return useQuery({
    queryKey: ["plugins", "icon", pluginId],
    queryFn: async () => {
      const blob = await fetchCapaIcon(pluginId!);
      return blob ? URL.createObjectURL(blob) : null;
    },
    enabled: !!pluginId,
    staleTime: Infinity,
  });
}

export function useAvailablePlugins(params: ListQueryParams = {}) {
  return useQuery({
    queryKey: ["plugins", "available", params] as const,
    // Unaliased `group_by` on the wire -- see `toQueryString`'s doc comment.
    queryFn: () =>
      api.get<Page<DiscoveredCapa>>(`/capas/available?${toQueryString(params, "group_by")}`),
    // The backend's own manifest-scan cache already has a 5s TTL (discovery.py),
    // so refetching more often than that only adds latency without ever
    // seeing newer data -- this is what made reopening the Capas page (up to
    // 200 rows) feel slow on every visit within a session, not just cold load.
    staleTime: 5_000,
  });
}

export function useInstallPluginFromDisk() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (pluginId: string) =>
      withConfirmedNames((confirmed) =>
        api.post<{ id: string; name: string; semver: string }>("/capas/install-from-disk", {
          pluginId,
          ...confirmed,
        }),
      ),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["plugins", "available"] });
      qc.invalidateQueries({ queryKey: ["plugins"] });
      // Installing makes an integration available on the Connections page.
      qc.invalidateQueries({ queryKey: ["connections"] });
    },
  });
}

export interface InstalledCustomCapa {
  id: string;
  pluginId: string;
  name: string;
  type: string;
  semver: string;
  trustLevel: string;
}

export function useInstallCustomCapa() {
  const qc = useQueryClient();
  return useMutation({
    // POST /capas already accepts a raw, wizard-built manifest -- no new
    // backend endpoint. `origin: "custom"` is the only thing that
    // distinguishes this from a disk-discovered catalog capa anywhere
    // downstream reads it.
    mutationFn: (body: { manifest: Record<string, unknown> }) =>
      withConfirmedNames((confirmed) =>
        api.post<InstalledCustomCapa>("/capas", {
          ...confirmed,
          manifest: body.manifest,
          origin: "custom",
          // Unlike a disk-discovered capa, nothing here has been through any
          // review -- it's whatever an admin typed into the wizard. Matches
          // the same origin->trust mapping seed/__init__.py already uses for
          // non-local capas, rather than falling back to the manifest's own
          // (unset) trust, which install_plugin would otherwise default to
          // "first_party".
          trustLevel: "community",
        }),
      ),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["plugins", "available"] });
      qc.invalidateQueries({ queryKey: ["plugins"] });
    },
  });
}

export function useEnablePlugin() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      pluginId,
      grantedPermissions,
    }: {
      pluginId: string;
      grantedPermissions: string[];
    }) =>
      withConfirmedNames((confirmed) =>
        api.post(`/capas/${pluginId}/enable`, { grantedPermissions, ...confirmed }),
      ),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["plugins", "available"] });
      qc.invalidateQueries({ queryKey: ["knowledge", "connectors"] });
      qc.invalidateQueries({ queryKey: ["connections"] });
    },
  });
}

export function useDisablePlugin() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ pluginId, reason }: { pluginId: string; reason?: string }) =>
      api.post(`/capas/${pluginId}/disable`, { reason }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["plugins", "available"] });
      qc.invalidateQueries({ queryKey: ["knowledge", "connectors"] });
    },
  });
}

export function useConfigurePlugin(pluginId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (values: Record<string, string>) =>
      withConfirmedNames((confirmed) =>
        api.post<{
          connectionId: string | null;
          credentialId?: string | null;
          appLogin?: AppLogin | null;
        }>(`/capas/${pluginId}/setup`, { values, ...confirmed }),
      ),
    onSuccess: () => connectionsChanged(qc),
  });
}

// ---- Skill authoring (§6.5) -------------------------------------------------

export interface CreateSkillBody {
  name: string;
  description: string;
  category: string;
  instructions: string;
  tools: string[];
  guardrails: string[];
}

export function useCreateSkill() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: CreateSkillBody) => api.post<Skill>("/skills", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.skills }),
  });
}

export interface UpdateSkillBody {
  name?: string;
  description?: string;
  category?: string;
  instructions?: string;
}

export function useUpdateSkill() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...body }: UpdateSkillBody & { id: string }) =>
      api.patch<Skill>(`/skills/${id}`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.skills }),
  });
}

/** Clears an archived skill's `deletedAt`, bringing it back into the default
 * (non-archived) list view. */
export function useRestoreSkill() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.post<Skill>(`/skills/${id}/restore`),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.skills }),
  });
}

/** One skill found at a remote source, with oc8's verdict on it. */
export interface ImportCandidate {
  name: string;
  description: string;
  instruction: string;
  path: string;
  tokens: number;
  /** "fits" | "tight" | "too_big" — judged against the department's own model. */
  verdict: string;
  warnings: string[];
}

export interface ImportPreview {
  source: string;
  budgetTokens: number;
  skills: ImportCandidate[];
}

/**
 * Look at a source WITHOUT importing anything.
 *
 * Not a query: it hits a stranger's server, so it happens when somebody asks
 * for it and not because a component rendered.
 */
export function usePreviewSkillImport() {
  return useMutation({
    mutationFn: (body: {
      source: string;
      departmentId?: string | null;
      budgetTokens?: number | null;
    }) => api.post<ImportPreview>("/skills/import/preview", body),
  });
}

export interface ImportResult {
  imported: { id: string; name: string; tokens: number }[];
  skipped: { name: string; reason: string }[];
  budgetTokens: number;
}

export function useImportSkills() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: {
      source: string;
      names: string[];
      departmentId?: string | null;
      budgetTokens?: number | null;
      acceptOversized?: boolean;
    }) => api.post<ImportResult>("/skills/import", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.skills }),
  });
}

/** What publishing a version did to the skill's existing assignments. */
export interface SkillVersionPublished extends Skill {
  assignmentsUpdated: number;
  assignmentsSkipped: number;
  /** Left on the old version because the caller may not change that agent. */
  assignmentsNotAllowed: number;
}

export interface PublishSkillVersionBody {
  skillId: string;
  /** Omitted: the server picks the next patch version. */
  semver?: string;
  instructions: string;
  tools?: string[];
  knowledge?: string[];
  guardrails?: string[];
  /** Move live assignments to the new version (those that still satisfy it). */
  updateAssignments?: boolean;
}

export function usePublishSkillVersion() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ skillId, ...body }: PublishSkillVersionBody) =>
      api.post<SkillVersionPublished>(`/skills/${skillId}/versions`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.skills }),
  });
}

/** Puts a customised shipped skill back on its (newest) shipped version. */
export function useResetSkill() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, updateAssignments }: { id: string; updateAssignments?: boolean }) =>
      api.post<SkillVersionPublished>(`/skills/${id}/reset`, { updateAssignments }),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.skills }),
  });
}

/** A new local skill from the source's current version; no assignments copied. */
export function useDuplicateSkill() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, name }: { id: string; name?: string }) =>
      api.post<Skill>(`/skills/${id}/duplicate`, { name }),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.skills }),
  });
}

export interface SkillAssignment {
  /** null for a skill the agent has by itself, with no assignment behind it. */
  id: string | null;
  agentId: string;
  skillId: string;
  skillName: string;
  skillVersionId: string;
  semver: string;
  enabled: boolean;
  /** Reaches the agent by itself through its capa; enabled=false is the
   * assignment that switches it off for this agent. */
  auto?: boolean;
  capa?: string | null;
}

export function useAgentSkills(agentId: string) {
  return useQuery({
    queryKey: ["agent-skills", agentId],
    queryFn: () => api.get<SkillAssignment[]>(`/agents/${agentId}/skills`),
    enabled: !!agentId,
  });
}

export function useAssignSkill() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      agentId,
      skillVersionId,
      enabled = true,
    }: {
      agentId: string;
      skillVersionId: string;
      /** false: switch the skill off for this agent (an automatic one, too). */
      enabled?: boolean;
    }) =>
      api.post<{ status: "assigned" | "already_assigned" | "disabled" | "already_disabled" }>(
        `/agents/${agentId}/skills`,
        { skillVersionId, enabled },
      ),
    onSuccess: (_d, v) => qc.invalidateQueries({ queryKey: ["agent-skills", v.agentId] }),
  });
}

export function useUnassignSkill() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ agentId, assignmentId }: { agentId: string; assignmentId: string }) =>
      api.delete<void>(`/agents/${agentId}/skills/${assignmentId}`),
    onSuccess: (_d, v) => qc.invalidateQueries({ queryKey: ["agent-skills", v.agentId] }),
  });
}

// ---- Credentials framework --------------------------------------------------

export interface CredentialTypeFieldDTO extends LoginFieldChoices {
  key: string;
  label: string;
  kind: "text" | "url" | "password" | "department" | "credential" | "select" | "access_list";
  required: boolean;
  default: string;
  placeholder: string;
  help: string;
  /** Shown only while the select field `field` holds one of `any_of`. */
  shown_when?: { field: string; any_of: string[] } | null;
  // Each field is passed through from the owning capa's manifest as a raw
  // dict (see CredentialTypeDTO.fields on the backend), not through a
  // CamelModel -- so, like PluginSetupField's snake_case passthrough above,
  // these translation maps keep the backend's snake_case keys. Populated by
  // capa-i18n's resolver when the capa's `i18n/<locale>.po` catalogs have a
  // match; absent keys/locales fall back to the source text.
  label_translations?: Record<string, string>;
  help_translations?: Record<string, string>;
  placeholder_translations?: Record<string, string>;
}

export interface CredentialTypeDTO {
  name: string;
  displayName: string;
  displayNameTranslations: Record<string, string>;
  fields: CredentialTypeFieldDTO[];
}

export interface CredentialDTO {
  id: string;
  name: string;
  credentialType: string;
  fieldValues: Record<string, unknown>;
  lastTestedAt: string | null;
  lastTestOk: boolean | null;
  createdAt: string;
  updatedAt: string;
  /** The departments this login is enabled for, or all of them. */
  departmentIds?: string[];
  allDepartments?: boolean;
  /** The agents it is granted to alone ("only this agent"). */
  agentIds?: string[];
  /** Required field keys without a value. */
  incomplete?: string[];
  /** Departments enabled for (or wired to) it and agents that chose it. */
  usedBy?: { departments: string[]; agents: string[] };
}

export function useCredentials(credentialType?: string, enabled = true) {
  return useQuery({
    queryKey: ["credentials", credentialType ?? "all"],
    queryFn: () =>
      api.get<CredentialDTO[]>(
        credentialType ? `/credentials?type=${encodeURIComponent(credentialType)}` : "/credentials",
      ),
    enabled,
  });
}

export function useCredentialTypes() {
  return useQuery({
    queryKey: ["credential-types"],
    queryFn: () => api.get<CredentialTypeDTO[]>("/credential-types"),
  });
}

export function useCreateCredential() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: {
      name: string;
      credentialType: string;
      fieldValues: Record<string, unknown>;
    }) => api.post<CredentialDTO>("/credentials", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["credentials"] }),
  });
}

export function useUpdateCredential() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      credentialId,
      ...body
    }: {
      credentialId: string;
      name?: string;
      fieldValues?: Record<string, unknown>;
    }) => api.patch<CredentialDTO>(`/credentials/${credentialId}`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["credentials"] }),
  });
}

/** Deletes a credential: the id, or `{credentialId, force}` to delete one
 *  still in use (the server answers 409 without `force`). */
export function useDeleteCredential() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (target: string | { credentialId: string; force?: boolean }) => {
      const { credentialId, force } =
        typeof target === "string" ? { credentialId: target, force: false } : target;
      return api.delete<void>(`/credentials/${credentialId}${force ? "?force=true" : ""}`);
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: ["credentials"] }),
  });
}

export function useTestCredential() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (credentialId: string) =>
      api.post<{ ok: boolean }>(`/credentials/${credentialId}/test`, {}),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["credentials"] }),
  });
}

// ---- Approval channels (§5.6) ------------------------------------------------
// A channel (Telegram, WhatsApp, ...) needs two separate things once its capa
// is installed and its bot credential configured: an ADMIN did that setup once
// (CapaSetupDialog), but each PERSON who should personally receive/decide
// approvals still has to link THEIR OWN chat -- a one-time code they send to
// the bot. These hooks cover that personal linking flow, not the admin setup.

export interface AvailableChannelDTO {
  id: string;
  /** What its capa calls it. */
  label: string;
  /** False: only a hint arrives there that something waits. */
  carriesContent: boolean;
}

/** An account the caller has linked themselves. */
export interface OwnChannelLinkDTO {
  id: string;
  channel: string;
  label: string;
  /** Not known to be a direct chat: nothing is sent there any more. */
  needsRelink: boolean;
  /** Their notices and approvals go here. */
  receives: boolean;
  createdAt: string;
}

export interface ChannelLinkCodeDTO {
  channel: string;
  code: string;
  expiresAt: string;
}

export interface ChannelBindingDTO {
  id: string;
  channel: string;
  label: string;
  userId: string;
  bound: boolean;
  /** Not known to be a direct chat: nothing is sent there any more. */
  needsRelink?: boolean;
  createdAt: string;
}

export function useAvailableChannels(enabled = true) {
  return useQuery({
    queryKey: ["channels", "available"],
    enabled,
    queryFn: () => api.get<AvailableChannelDTO[]>("/channels"),
  });
}

export function useOwnChannelLinks(enabled = true) {
  return useQuery({
    queryKey: ["channels", "mine"],
    enabled,
    queryFn: () => api.get<OwnChannelLinkDTO[]>("/channels/mine"),
  });
}

export function useEndOwnChannelLink() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (linkId: string) => api.delete<void>(`/channels/mine/${linkId}`),
    // After a failure too: the link may have ended elsewhere meanwhile.
    onSettled: () => qc.invalidateQueries({ queryKey: ["channels"] }),
  });
}

/** Everybody's links in the organisation (`channel:view`). */
export function useChannelBindings(enabled = true) {
  return useQuery({
    queryKey: ["channels", "bindings"],
    enabled,
    queryFn: () => api.get<ChannelBindingDTO[]>("/channels/bindings"),
  });
}

export function useRequestChannelLink() {
  return useMutation({
    mutationFn: (channel: string) =>
      api.post<ChannelLinkCodeDTO>(`/channels/${encodeURIComponent(channel)}/link`),
  });
}

export function useRevokeChannelBinding() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (bindingId: string) => api.delete<void>(`/channels/bindings/${bindingId}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["channels"] }),
  });
}

// ---- Always-allowed tools ("always allow for me") ----------------------------
// The caller's own rules, made on an approval card and revoked on the profile.

export interface ToolAllowRule {
  id: string;
  agentId: string;
  agentName: string;
  /** null for a core tool, and once the connection is gone. */
  connectionName: string | null;
  toolKey: string;
  /** The web host (or the web-search scope) the rule is limited to; null
   *  for the whole tool. */
  scope?: string | null;
  createdAt: string;
}

export function useToolAllowRules() {
  return useQuery({
    queryKey: ["tool-allow-rules"],
    queryFn: () => api.get<ToolAllowRule[]>("/tool-allow-rules"),
  });
}

export function useRevokeToolAllowRule() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (ruleId: string) =>
      api.delete<void>(`/tool-allow-rules/${encodeURIComponent(ruleId)}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["tool-allow-rules"] }),
  });
}

// ---- Secret store (§12.3) ---------------------------------------------------
// Metadata only. The API has no resolve-over-HTTP endpoint and SecretDTO carries
// no value field, so a secret's plaintext can never reach the browser — not even
// the one that just stored it.

export interface SecretMeta {
  id: string;
  name: string;
  kind: string;
  keyVersion: string;
  createdAt: string;
}

export function useSecrets() {
  return useQuery({
    queryKey: ["secrets"],
    queryFn: () => api.get<SecretMeta[]>("/secrets"),
  });
}

export function useCreateSecret() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { name: string; value: string; kind?: string }) =>
      api.post<SecretMeta>("/secrets", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["secrets"] }),
  });
}

export function useDeleteSecret() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/secrets/${id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["secrets"] }),
  });
}

// ---- Company backup / restore -----------------------------------------------
// `exportBackup` (api.ts) is called directly from the panel, not wrapped in a
// hook — a browser download has nothing worth caching.

export function usePreviewBackup() {
  return useMutation({
    mutationFn: (file: File) => previewBackup(file),
  });
}

// ---- Capa export -------------------------------------------------------
// `downloadCapaExport` (api.ts) is called directly from the wizard, not
// wrapped in a hook -- same reasoning as `exportBackup` above: a browser
// download has nothing worth caching.

export function usePreviewCapaExport() {
  return useMutation({
    mutationFn: (items: CapaExportItemInput[]) => previewCapaExport(items),
  });
}

export function useRestoreBackup() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      file,
      confirmName,
      passphrase,
    }: {
      file: File;
      confirmName: string;
      passphrase?: string;
    }) => restoreBackup(file, confirmName, passphrase),
    // A restore replaces essentially the entire tenant's data in place, so
    // every cached query is stale, not just a handful of keys — drop the
    // whole cache rather than trying to enumerate what changed.
    onSuccess: () => qc.invalidateQueries(),
  });
}

// --- oc8 Copilot (backend/src/oc8/api/v1/copilot.py) ---
// `copilot:manage` is tenant-wide and org_admin-only (a prepared proposal can
// name any agent in any department); `copilot:view` gates reading the list.
// CopilotDock itself only requires `copilot:use`, so callers of these hooks
// must gate them individually — see PendingProposals in copilot-dock.tsx for
// both the `enabled: can("copilot:view")` query gate and the
// `can("copilot:manage")` gate on the Apply/Reject buttons.

export interface CopilotOperationRef {
  label: string;
  // operation_references() (backend/src/oc8/copilot/capabilities.py) returns
  // a flat {agentId|pluginId|integrationId|configurationRef: string} record,
  // never an array.
  references: Record<string, string>;
  /** Every field it changes, for who may confirm it (`ChangeDTO`). */
  lines?: ChangeLineDTO[] | null;
  /** The rules it sets, with ⏳ / ✅ / ⚠️ and "Verstanden als …". */
  rules?: BuilderRuleDTO[];
  /** The rules it removes ("Wird entfernt"), as they read today. */
  removed?: BuilderRuleDTO[];
  /** The own actions it adds, each with its check. */
  ownActions?: BuilderOwnActionDTO[];
}

export interface CopilotProposal {
  id: string;
  status: string;
  revision: number;
  operations: CopilotOperationRef[];
  /** Why it cannot be applied by anybody (`proposals.refusal_of`); it can be rejected. */
  refusal?: string | null;
  /** Applied, but held in these agents' pending drafts: runs keep the
   *  published version until somebody publishes the draft. */
  awaitingPublish?: { agentId: string; name: string }[];
  /** Set, with nothing of its content beside it, while its system is blocked. */
  hiddenBecause?: "blocked" | null;
}

// The tenant's single standing Assistant agent (GET /assistant,
// backend/src/oc8/api/v1/chat.py -- get_or_create_assistant under the hood,
// so this also lazily provisions it on first call). One agent id per tenant,
// never changes under a session, so this never needs invalidating.
export function useAssistant() {
  return useQuery({
    queryKey: ["assistant"],
    queryFn: () => api.get<{ agentId: string }>("/assistant"),
    staleTime: Infinity,
  });
}

// The Assistant's id as the cache already knows it, never fetched from here: a
// member without copilot:use would get a 403 on every chat. The dock loads it; the Oscar page does not need it (it tells Conversation itself).
// Until it is cached, any other chat is not taken for Oscar's.
export function useKnownAssistant() {
  return useQuery({
    queryKey: ["assistant"],
    queryFn: () => api.get<{ agentId: string }>("/assistant"),
    staleTime: Infinity,
    enabled: false,
  });
}

export function useCopilotProposal(proposalId: string | null) {
  return useQuery({
    queryKey: ["copilot", "proposal", proposalId],
    queryFn: () => api.get<CopilotProposal>(`/copilot/proposals/${proposalId}`),
    enabled: !!proposalId,
  });
}

// Everything the Assistant has drafted and nobody has answered yet
// (GET /copilot/proposals, backend/src/oc8/api/v1/copilot.py). "draft" is the
// only status `create_proposal` ever writes, so it is this system's word for
// "waiting for a human".
//
// Listed by status rather than correlated to a chat message on purpose: the
// `propose_change` tool answers the model with a German sentence naming the
// id, and a sentence is not an API. Listing also covers a proposal the
// Assistant raised over Telegram, which no web transcript mentions at all.
//
// Polled on the same 2s cadence the chat transcript uses while a run is in
// flight (hooks-chat.ts's useChatMessages), so a proposal made mid-answer
// appears without the reader having to reload.
export function useCopilotProposals(options?: { enabled?: boolean; poll?: boolean }) {
  return useQuery({
    queryKey: ["copilot", "proposals"],
    queryFn: () => api.get<CopilotProposal[]>("/copilot/proposals"),
    enabled: options?.enabled ?? true,
    refetchInterval: options?.poll ? 2000 : false,
  });
}

export function useApplyCopilotProposal() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (proposalId: string) =>
      api.post<CopilotProposal>(`/copilot/proposals/${proposalId}/apply`),
    onSuccess: (proposal) => {
      qc.setQueryData(["copilot", "proposal", proposal.id], proposal);
      // A proposal, once applied, may have touched agents, departments,
      // budgets or almost anything else the copilot can see — invalidating
      // the whole cache is the same call `useRestoreBackup` makes for the
      // same reason: enumerating what changed costs more than refetching.
      // This sweep covers the pending list too.
      qc.invalidateQueries();
    },
  });
}

export function useRejectCopilotProposal() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (proposalId: string) =>
      api.post<CopilotProposal>(`/copilot/proposals/${proposalId}/reject`),
    onSuccess: (proposal) => {
      qc.setQueryData(["copilot", "proposal", proposal.id], proposal);
      // Narrow, unlike apply: a rejection changes nothing but the proposal's
      // own status, so only the pending list has to be re-read.
      qc.invalidateQueries({ queryKey: ["copilot", "proposals"] });
    },
  });
}

// ---- Agent/department/tenant KPIs (Agent KPIs & Statistics plan, Task 6) --
// consumed by the Agent Overview tab (Task 7), the Department page (Task 8),
// and the Statistics page (Task 9). Backend: GET /agents/{id}/kpis,
// GET /departments/{id}/kpis, GET /kpis (Task 4,
// backend/src/oc8/api/v1/kpis.py) -- all three return the same
// `KPIDTO`-shaped fields (camelCase on the wire via `CamelModel`), so one
// `KPIData` interface covers all of them. ----

export interface KPIData {
  runCount: number;
  totalDurationMs: number | null;
  executionDurationMs: number | null;
  approvalWaitMs: number | null;
  responseTimeMs: number | null;
  avgToolCallDurationMs: number | null;
}

export interface KPIFilterParams {
  dateFrom?: string;
  dateTo?: string;
}

// Small local query-string helper for the KPI endpoints' own param shapes
// (dateFrom/dateTo, plus /kpis' extra agentId/departmentId/groupBy/status) --
// distinct from `toQueryString`, which is specific to the `ListQueryParams`/
// `Page<T>` search-filter-group-paginate contract these endpoints don't use.
// Filters out `undefined` (and `null`) so an unset filter never appears on
// the wire as the literal string "undefined".
function buildQuery(params?: Record<string, unknown>): string {
  if (!params) return "";
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null) q.set(k, String(v));
  }
  const s = q.toString();
  return s ? `?${s}` : "";
}

export function useAgentKpis(agentId: string, params?: KPIFilterParams) {
  return useQuery({
    queryKey: ["agents", agentId, "kpis", params] as const,
    queryFn: () =>
      api.get<KPIData>(`/agents/${agentId}/kpis${buildQuery(params as Record<string, unknown>)}`),
    enabled: !!agentId,
  });
}

export function useDepartmentKpis(departmentId: string, params?: KPIFilterParams) {
  return useQuery({
    queryKey: ["departments", departmentId, "kpis", params] as const,
    queryFn: () =>
      api.get<KPIData>(
        `/departments/${encodeURIComponent(departmentId)}/kpis${buildQuery(params as Record<string, unknown>)}`,
      ),
    enabled: !!departmentId,
  });
}

export interface TenantKPIFilterParams extends KPIFilterParams {
  agentId?: string;
  departmentId?: string;
  groupBy?: "agent" | "department" | "day" | "week" | "month";
  status?: string;
}

// Ungrouped (no `groupBy`): bare `KPIData`. Grouped: `{ rows: (KPIData &
// { groupKey: string })[] }` -- FastAPI's own `response_model` is unset on
// `GET /kpis` for the same reason (kpis.py's `tenant_kpis` docstring), since
// the two shapes can't be expressed as one type. Callers narrow on
// `"rows" in data` (or by checking whether they passed a `groupBy`).
export function useTenantKpis(params?: TenantKPIFilterParams) {
  return useQuery({
    queryKey: ["kpis", params] as const,
    queryFn: () =>
      api.get<KPIData | { rows: (KPIData & { groupKey: string })[] }>(
        `/kpis${buildQuery(params as Record<string, unknown>)}`,
      ),
    // A 422 here is the backend's MAX_BUCKETS/MAX_GROUPS cap rejection --
    // deterministic for the current filters, so retrying can only repeat the
    // same failure while delaying the "too many results, narrow your filter"
    // message the caller shows instead. Every other failure (network blip,
    // 5xx) keeps the default retry-3 behavior.
    retry: (failureCount, error) => {
      if (error instanceof ApiError && error.status === 422) return false;
      return failureCount < 3;
    },
  });
}

/** One row of `GET /stats/feedback`: answer ratings for one agent and model.
 *  `model` is null for a rating that predates naming it. Like `GET /kpis`'
 *  agent rows, a personal agent gets none. */
export interface FeedbackCount {
  agentId: string;
  agentName: string;
  /** The tenant Assistant (Oscar): shown as "Oscar", not its stored name. */
  isAssistant: boolean;
  model: string | null;
  up: number;
  down: number;
}

export type FeedbackCountFilterParams = Omit<TenantKPIFilterParams, "groupBy" | "status">;

/** Answer feedback per agent and model -- same gate and filters as `GET /kpis`. */
export function useFeedbackCounts(params?: FeedbackCountFilterParams) {
  return useQuery({
    queryKey: ["stats", "feedback", params] as const,
    queryFn: () =>
      api.get<FeedbackCount[]>(`/stats/feedback${buildQuery(params as Record<string, unknown>)}`),
    // A 404 is the filter naming an agent or department whose feedback is
    // not counted -- deterministic, so retrying only delays saying so.
    retry: (failureCount, error) => {
      if (error instanceof ApiError && error.status === 404) return false;
      return failureCount < 3;
    },
  });
}

// ---- Widget-based "My Work" dashboard (§ My Work Widget Dashboard plan) ----

export type WidgetType =
  | "chat"
  | "approvals"
  | "reports"
  | "budget"
  | "activity"
  | "tasks"
  | "needs-me"
  | "data_board";

export interface WidgetInstance {
  id: string;
  type: WidgetType;
  x: number;
  y: number;
  w: number;
  h: number;
  config: Record<string, unknown>;
}

export interface DashboardLayoutDTO {
  widgets: WidgetInstance[];
  templateId: string | null;
}

export interface DashboardTemplateDTO {
  id: string;
  name: { en: string; de: string };
  widgets: WidgetInstance[];
}

export function useDashboardLayout() {
  return useQuery({
    queryKey: ["dashboard", "layout"],
    queryFn: () => api.get<DashboardLayoutDTO | null>("/dashboard/layout"),
  });
}

export function useSaveDashboardLayout() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: DashboardLayoutDTO) =>
      api.put<DashboardLayoutDTO>("/dashboard/layout", body),
    onSuccess: (data) => qc.setQueryData(["dashboard", "layout"], data),
  });
}

export function useDashboardTemplates() {
  return useQuery({
    queryKey: ["dashboard", "templates"],
    queryFn: () => api.get<DashboardTemplateDTO[]>("/dashboard/templates"),
  });
}

export interface DashboardPresetDTO {
  id: string;
  name: string;
  widgets: WidgetInstance[];
  scope: "personal" | "tenant";
  /** Whether the caller created this preset -- combine with `settings:manage`
   * (via `useMay()`) to decide whether a delete control should show for a
   * `scope: "tenant"` preset the caller didn't create themselves. */
  mine: boolean;
}

export function useDashboardPresets() {
  return useQuery({
    queryKey: ["dashboard", "presets"],
    queryFn: () => api.get<DashboardPresetDTO[]>("/dashboard/presets"),
  });
}

export function useSaveDashboardPreset() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { name: string; widgets: WidgetInstance[]; scope: "personal" | "tenant" }) =>
      api.post<DashboardPresetDTO>("/dashboard/presets", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["dashboard", "presets"] }),
  });
}

export function useDeleteDashboardPreset() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete(`/dashboard/presets/${id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["dashboard", "presets"] }),
  });
}

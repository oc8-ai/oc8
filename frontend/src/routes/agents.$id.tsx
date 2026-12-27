import { createFileRoute, Link, useNavigate } from "@tanstack/react-router";
import {
  Loader2,
  ArrowLeft,
  AlertTriangle,
  BookOpen,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Circle,
  CircleDot,
  Clock,
  Copy,
  Crown,
  Download,
  FileText,
  Inbox,
  Lock,
  MessageSquare,
  Play,
  Plug,
  Repeat,
  Save,
  Search,
  Shield,
  ShieldCheck,
  StopCircle,
  Timer,
  Trash2,
  UserCheck,
  Sparkles,
  Plus,
  Webhook,
  X,
  Wrench,
  XCircle,
} from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { toast } from "sonner";
import { LineChart, Line, XAxis, CartesianGrid } from "recharts";
import {
  mayActOn,
  useClarifications,
  useStanding,
  useActivity,
  useAgentKpis,
  useAgentMemory,
  useAgentMemoryAction,
  useAgents,
  useAgentSkills,
  useAgentSupervisor,
  useAgentTriggers,
  useTriggerEvents,
  useAgentWorkspaceFiles,
  type WorkspaceFileDTO,
  useAnswerRun,
  useAssignSkill,
  useCancelRun,
  useCreateAgentTrigger,
  useCreateGrant,
  useDeleteAgent,
  useDeleteAgentMemory,
  useUpdateAgentMemory,
  useDeleteAgentTrigger,
  useUpdateAgentTrigger,
  isTerminalRunState,
  useKnowledgeBases,
  useRenameAgent,
  useAgentRuns,
  useRun,
  useAgentActiveRunState,
  useRunAgent,
  useSetAgentSupervisor,
  useSkills,
  useModels,
  useSwitchAgentModel,
  useTenantKpis,
  useUnassignSkill,
  useMcpConnections,
  useMcpLogins,
  type McpLoginDTO,
  type ModelDTO,
  type RunDTO,
  type RunSummaryDTO,
  type RunTodoDTO,
  type SkillAssignment,
  type TriggerDTO,
  useMyPersonalDepartment,
} from "@/lib/hooks";
import {
  useAgentToolAccess,
  useResetAgentToolAccess,
  useSetAgentToolAccess,
  useIntegrations,
  loginForAnotherAgent,
} from "@/lib/connections";
import { AgentBoardsSection } from "@/components/boards/agent-boards-section";
import { ChartContainer, ChartTooltip, ChartTooltipContent } from "@/components/ui/chart";
import { CredentialPicker } from "@/components/credential-picker";
import { SystemConnectDialog } from "@/components/systems/system-connect-dialog";
import { Button } from "@/components/ui/button";
import { LoginSelect } from "@/components/login-select";
import { DiscussWithCopilot } from "@/components/conversation/discuss-with-copilot";
import { describeGuardrailSaveError } from "@/components/tool-guardrail-table";
import {
  AutoRouterBadge,
  isAutoProvider,
  modelAssignmentLabel,
  SUBSCRIPTION_PROVIDER,
  SubscriptionRiskBadge,
  supportsRawParams,
} from "@/routes/models";
import {
  extraToPairs,
  pairsToExtra,
  RawParamsEditor,
  type RawParamPair,
} from "@/components/raw-params-editor";
import { downloadFileAttachment } from "@/lib/api";
import {
  toolNarrowing,
  useAgent,
  useUpdateNarrowing,
  type AgentDetail as AgentDetailData,
} from "@/lib/hooks-agent-detail";
import { setViewedAgent } from "@/lib/live/toast-for-event";
import { AgentAvatar } from "@/components/agent-avatar";
import { Panel, StatusPill } from "@/components/app-shell";
import {
  type Agent,
  type AgentStatus,
  type ActivityItem,
  type KnowledgeBase,
  type Supervisor,
} from "@/lib/mock-data";
import { type Skill } from "@/lib/skills";
import { AgentPauseButton } from "@/components/agent-pause-button";
import { AgentPublishBar } from "@/components/agent-publish-bar";
import { ApplyBadge, type ApplyWhen } from "@/components/apply-badge";
import { StoppingNotice, useStopping } from "@/components/run-stop";
import { AgentVersionsTab } from "@/components/agent-versions-tab";
import { AgentBatchTab } from "@/components/agent-batch-tab";
import { AgentTestsTab } from "@/components/agent-tests-tab";
import { AgentRuntimePanel } from "@/components/agent-runtime-panel";
import { LiveTimeline } from "@/components/conversation/live-timeline";
import { urlId } from "@/lib/ids";
import { reasonOf, useScheduleWork } from "@/lib/schedule-work";
import { webhookLabels } from "@/lib/webhook-labels";
import { InlineRename } from "@/components/inline-rename";
import { AgentInstructionsPanel } from "@/components/agent-instructions-panel";
import { KnowledgeAssignment } from "@/components/knowledge-assignment";
import { MemoryPanel } from "@/components/memory-panel";
import { AgentLearningSwitch } from "@/components/agent-learning-switch";
import { RunComponents } from "@/components/run-record-card";
import { RunFailureReason, RunModelSteps } from "@/components/run-reasoning";
import { EffortField } from "@/components/effort-field";
import { AgentToolAccessPanel } from "@/components/connections/agent-tool-access";
import { AccessRefusedNotice } from "@/components/connections/access-refused-notice";
import { SystemChangedNotice } from "@/components/connections/system-changed-notice";
import { ConnectionRequiredNotice } from "@/components/connections/connection-required-notice";
import { ToolNotices } from "@/components/connections/tool-notices";
import { ToolDeniedNotice } from "@/components/connections/tool-denied-notice";
import { RunStartPhase } from "@/components/run-start-phase";
import { RunThingNotice } from "@/components/run-thing-notice";
import { isStartPhase, phaseLabel } from "@/lib/run-start-phase";
import { fill } from "@/components/connections/texts";
import { TriggerOwner } from "@/components/connections/trigger-owner";
import {
  PolledEventTriggerPanel,
  eventSourceName,
  polledEventTabLabels,
} from "@/components/polled-event-trigger";
import { ScheduleEditor } from "@/components/schedule-editor";
import { TriggerAlsoRunsDialog } from "@/components/trigger-also-runs-dialog";
import { ContentWithheld } from "@/components/data-rights/content-withheld";
import { AgentReleasesPanel } from "@/components/data-rights/agent-releases-panel";
import { WebhookMessagesSwitch } from "@/components/webhook-messages-switch";
import { cronWords } from "@/components/conversation/cron-words";
import { RunStateBadge } from "@/components/run-state-badge";
import { StatCard } from "@/components/stat-card";
import { formatMs } from "@/lib/format";
import { cn } from "@/lib/utils";
import { useLang, useT } from "@/lib/i18n";
import { formatTokens } from "@/lib/run-model-steps";
import { useMay, useMayInDepartment, useMayManageAgent } from "@/lib/governance-hooks";
import { useConfirm } from "@/hooks/use-confirm";
import { chatModels } from "@/lib/model-capability";
import { AgentRulesPanel } from "@/components/guardrails/agent-rules-panel";
import { AddToolPicker } from "@/components/add-tool-picker";
import { Switch } from "@/components/ui/switch";
import { AgentTemplateSharingPanel } from "@/components/agent-template-sharing-panel";
import { AgentWebSearchPanel } from "@/components/agent-web-search-panel";

// One empty list for a reader who may not list knowledge bases (403): a
// fresh `[]` per render would re-run the knowledge seeding effect below on
// every render, for ever.
const NO_BASES: KnowledgeBase[] = [];

// Mirrors mapAgentStatus in src/lib/live/apply-event.ts (not exported there).
// Handles BOTH vocabularies: the WS "agent.status" event carries the raw
// backend column ("idle", "waiting_for_approval", ...), while the REST
// agent endpoints already pre-map through AGENT_STATUS_TO_UI
// (backend/src/oc8/api/v1/_serializers.py) and send "waiting_for_task"
// directly -- so an already-mapped value must pass through unchanged
// rather than fall into the "anything else" bucket below.
function mapAgentStatus(s: string): AgentStatus {
  if (s === "running") return "running";
  if (s === "error") return "error";
  if (s === "idle" || s === "waiting_for_task") return "waiting_for_task";
  if (s === "paused" || s === "waiting_for_approval" || s === "pending_approval") return "paused";
  // stopped | anything else -> paused
  return "paused";
}

export interface AgentSearch {
  /** The tab to open; the old "chat" tab is now "live". */
  tab?: TabId;
  /** A run for the Live Log ("Technical view" on the Live tab). */
  runId?: string;
  /** A batch open on the Batch tab. */
  batchId?: string;
  /** A webhook the settings open at. */
  trigger?: string;
}

export const Route = createFileRoute("/agents/$id")({
  validateSearch: (search: Record<string, unknown>): AgentSearch => {
    const raw = search.tab === "chat" ? "live" : search.tab;
    const tab = TAB_IDS.find((id) => id === raw);
    const runId = urlId(search.runId);
    const batchId = urlId(search.batchId);
    const trigger = urlId(search.trigger);
    return {
      ...(tab ? { tab } : {}),
      ...(runId ? { runId } : {}),
      ...(batchId ? { batchId } : {}),
      ...(trigger ? { trigger } : {}),
    };
  },
  component: AgentDetail,
  notFoundComponent: () => (
    <div className="p-8 text-center text-muted-foreground">Agent not found.</div>
  ),
});

const TAB_IDS = [
  "overview",
  "instructions",
  "guardrails",
  "livelog",
  "live",
  "files",
  "config",
  "skills",
  "memory",
  "history",
  "versions",
  "tests",
  "batch",
] as const;
type TabId = (typeof TAB_IDS)[number];

/** The tabs that are nothing but what a personal agent did: its runs (Live,
 *  Live log, History), its files and its memory. */
const PRIVATE_TABS: ReadonlySet<TabId> = new Set([
  "live",
  "livelog",
  "history",
  "files",
  "memory",
  "batch",
]);

/** The agent page's tabs. The Live Log ("livelog") is no tab of its own: it
 *  is the Live tab's technical view, opened from its "Technical view" link
 *  (`?tab=livelog&runId=...`), so while it is open the Live tab is current. */
export function AgentTabBar({ tab, onSelect }: { tab: TabId; onSelect: (tab: TabId) => void }) {
  const t = useT();
  const tabs: { id: TabId; label: string }[] = [
    { id: "overview", label: t("Overview", "Übersicht") },
    { id: "instructions", label: t("Instructions", "Anweisungen") },
    { id: "guardrails", label: t("Tools & Access", "Tools & Zugriff") },
    { id: "live", label: t("Live", "Live") },
    { id: "files", label: t("Files", "Dateien") },
    { id: "config", label: t("Configuration", "Konfiguration") },
    { id: "skills", label: t("Skills", "Skills") },
    { id: "memory", label: t("Memory", "Gedächtnis") },
    { id: "history", label: t("History", "Verlauf") },
    { id: "versions", label: t("Versions", "Versionen") },
    { id: "tests", label: t("Tests", "Tests") },
    { id: "batch", label: t("Batch", "Batch") },
  ];
  const current = tab === "livelog" ? "live" : tab;
  return (
    <div className="flex gap-1 overflow-x-auto border-b border-border">
      {tabs.map((tb) => (
        <button
          key={tb.id}
          type="button"
          onClick={() => onSelect(tb.id)}
          aria-current={current === tb.id ? "page" : undefined}
          className={cn(
            "-mb-px border-b-2 px-4 py-2 text-sm transition",
            current === tb.id
              ? "border-primary text-primary"
              : "border-transparent text-muted-foreground hover:text-foreground",
          )}
        >
          {tb.label}
        </button>
      ))}
    </div>
  );
}

function AgentDetail() {
  const t = useT();
  // Not a UUID: nothing is fetched and the page says the agent wasn't found.
  const { id: rawId } = Route.useParams();
  const id = urlId(rawId) ?? "";
  const { data: agent, isLoading } = useAgent(id);
  // Suppress toasts (Toast v2) for events about this agent while its Live Log
  // is open — the user is already watching it live.
  useEffect(() => {
    setViewedAgent(id || null);
    return () => setViewedAgent(null);
  }, [id]);
  // KB-assignment picker for this agent, not a paginated list view.
  const { data: allBasesPage } = useKnowledgeBases({ pageSize: 200 });
  const allBases = allBasesPage?.items ?? NO_BASES;
  const runAgent = useRunAgent();
  const { data: models = [] } = useModels();
  // WRITE authority for THIS agent — tenant-wide `agent:manage`, OR a live seat
  // in the agent's OWN department carrying the `agentManage` toggle. Neither
  // is the `agent:view` that put the page on the screen. Gates all three
  // agent:manage-reachable controls below: the narrowing editor's Save, the
  // skill-assign button, and the model select.
  //
  // Never for a personal agent read by someone other than its owner
  // (`contentHidden`): only the owner's seat may write there, whatever the
  // caller holds tenant-wide, so every write control would 404.
  const mayManageDept = useMayManageAgent()(agent?.departmentId);
  const mayManage = mayManageDept && !agent?.contentHidden;
  const renameAgent = useRenameAgent();
  const search = Route.useSearch();
  const [tab, setTab] = useState<TabId>(search.tab ?? "overview");
  // Id of the most recently enqueued run for this agent (drives the Live Log
  // transcript below via useRun). Resets on page load — the user re-runs to
  // reattach to a fresh run; older runs remain visible in History.
  const [runId, setRunId] = useState<string | null>(search.runId ?? null);
  // A link into this page (the Live tab's "Technical view") picks the tab
  // and the run, also when the page is already open.
  useEffect(() => {
    if (search.tab) setTab(search.tab);
    if (search.runId) setRunId(search.runId);
  }, [search.tab, search.runId]);
  const navigate = useNavigate();
  /** A tab click also goes into the address bar, so a stale ?tab= never
   *  lingers and the same "Technical view" link works again. */
  function selectTab(next: TabId) {
    setTab(next);
    void navigate({
      to: "/agents/$id",
      params: { id: rawId },
      search: { tab: next },
      replace: true,
    });
  }
  const [runPickerOpen, setRunPickerOpen] = useState(false);
  const [runTask, setRunTask] = useState("");
  // Which knowledge bases are enabled directly on this agent. Seeded from the
  // real bases (useKnowledgeBases) once both the agent and the bases resolve.
  const [agentKbs, setAgentKbs] = useState<string[]>([]);
  useEffect(() => {
    if (!agent) return;
    setAgentKbs(allBases.filter((kb) => kb.linkedAgents.includes(agent.id)).map((kb) => kb.id));
  }, [agent, allBases]);

  if (isLoading) {
    return (
      <div className="space-y-6">
        <Link
          to="/agents"
          className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-primary"
        >
          <ArrowLeft className="h-4 w-4" /> {t("Back to agents", "Zurück zu Agenten")}
        </Link>
        <Panel className="p-8 text-center text-sm text-muted-foreground">
          {t("Loading agent…", "Agent wird geladen…")}
        </Panel>
      </div>
    );
  }

  if (!agent) {
    return (
      <div className="space-y-6">
        <Link
          to="/agents"
          className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-primary"
        >
          <ArrowLeft className="h-4 w-4" /> {t("Back to agents", "Zurück zu Agenten")}
        </Link>
        <Panel className="p-8 text-center text-sm text-muted-foreground">
          {t(
            "Agent not found, or you don't have access.",
            "Agent nicht gefunden oder kein Zugriff.",
          )}
        </Panel>
      </div>
    );
  }

  const status = mapAgentStatus(agent.status);
  const deptEnabled = agent.departmentId
    ? allBases.filter((kb) => kb.linkedDepartments.includes(agent.departmentId!)).map((kb) => kb.id)
    : [];

  function submitRun() {
    // Task is optional -- the agent's own Instructions (mission) are already
    // sent as its standing system prompt on every run (agent/preamble.py),
    // so a blank field isn't a blank run. This mirrors the placeholder
    // ScheduleEditor/new-agent-dialog.tsx already send for cron-triggered
    // runs, which have no human typing a task either.
    const task =
      runTask.trim() || t(`Manual run for ${agent!.name}`, `Manueller Lauf für ${agent!.name}`);
    runAgent.mutate(
      { agentId: agent!.id, task },
      {
        onSuccess: (data: RunDTO) => {
          setRunId(data.id);
          setRunPickerOpen(false);
          setRunTask("");
          setTab("live");
          toast.success(t(`Run started · ${agent!.name}`, `Lauf gestartet · ${agent!.name}`));
        },
        onError: () => toast.error(t("Couldn't start run", "Lauf konnte nicht gestartet werden")),
      },
    );
  }

  return (
    <div className="space-y-6">
      <Link
        to="/agents"
        className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-primary"
      >
        <ArrowLeft className="h-4 w-4" /> {t("Back to agents", "Zurück zu Agenten")}
      </Link>

      <Panel className="p-6">
        <div className="grid grid-cols-[minmax(0,1fr)_auto] items-start gap-4 sm:flex sm:items-center sm:justify-between">
          <div className="flex min-w-0 items-center gap-4">
            <div className="relative shrink-0">
              <AgentAvatar seed={agent.id} size={56} background="squircle" title={agent.name} />
              {agent.isLead && (
                <Crown
                  className="absolute -top-2 -right-2 h-5 w-5 text-[color:var(--status-warning)]"
                  fill="currentColor"
                />
              )}
            </div>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <InlineRename
                  value={agent.name}
                  disabled={!mayManage}
                  label={t("Rename agent", "Agent umbenennen")}
                  headingClassName="truncate font-serif text-3xl"
                  editHint={<ApplyBadge when="now" />}
                  onSave={(name) =>
                    renameAgent.mutateAsync(
                      { agentId: agent.id, name },
                      {
                        onError: () =>
                          toast.error(
                            t("Couldn't rename the agent", "Agent konnte nicht umbenannt werden"),
                          ),
                      },
                    )
                  }
                />
                {agent.isLead && (
                  <span className="inline-flex items-center gap-1 rounded-full border border-[color:var(--status-warning)]/50 bg-[color:var(--status-warning)]/15 px-2 py-0.5 text-[10px] font-medium uppercase tracking-wider text-[color:var(--status-warning)]">
                    <Crown className="h-3 w-3" fill="currentColor" />{" "}
                    {t("Team lead", "Teamleitung")}
                  </span>
                )}
              </div>
              <div className="mt-1 flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
                <span>{agent.role}</span>
                <span>·</span>
                <span>{agent.llm}</span>
                {agent.departmentName && (
                  <>
                    <span>·</span>
                    <span>{agent.departmentName}</span>
                  </>
                )}
              </div>
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            {/* The run list behind the run-state badge is the owner's alone
                (a 404 for anybody else); the current run's state is metadata
                they keep (R2). */}
            {agent.contentHidden ? (
              <HeaderStatusPill
                agentId={agent.id}
                status={status}
                runId={agent.currentRunId ?? null}
                metadataOnly
                runState={agent.currentRunState ?? null}
              />
            ) : (
              <HeaderStatusPill agentId={agent.id} status={status} runId={runId} />
            )}
            <AgentPauseButton agent={agent} mayManage={mayManage} />
            <DeleteAgentButton agent={agent} mayManage={mayManage} />
            <AgentStartActions
              agent={agent}
              running={status === "running"}
              busy={runAgent.isPending}
              onRunNow={() => setRunPickerOpen(true)}
            />
          </div>
        </div>
      </Panel>

      {/* Above the tabs, not inside one: an edit made on the Guardrails tab has
          to be publishable from wherever the operator ends up, and a bar that
          lives inside a tab is a bar half the people who need it never see. */}
      <AgentPublishBar
        agentId={agent.id}
        departmentId={agent.departmentId}
        mayManage={mayManage}
        contentHidden={agent.contentHidden ?? false}
      />

      {runPickerOpen && !agent.contentHidden && (
        <div
          className="fixed inset-0 z-40 grid place-items-center bg-black/60 p-4 backdrop-blur-sm"
          onClick={() => setRunPickerOpen(false)}
        >
          <div
            className="w-full max-w-md overflow-hidden rounded-xl border border-border bg-panel shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-border px-5 py-4">
              <div>
                <div className="text-[11px] uppercase tracking-widest text-muted-foreground">
                  {t("New run", "Neuer Lauf")}
                </div>
                <h2 className="font-serif text-xl">{t("Run now", "Jetzt ausführen")}</h2>
              </div>
              <button
                type="button"
                onClick={() => setRunPickerOpen(false)}
                className="grid h-8 w-8 place-items-center rounded-md border border-border text-muted-foreground transition hover:text-foreground"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="p-5">
              <label className="block text-xs uppercase tracking-wider text-muted-foreground">
                {t("Task (optional)", "Aufgabe (optional)")}
              </label>
              <textarea
                autoFocus
                rows={4}
                value={runTask}
                onChange={(e) => setRunTask(e.target.value)}
                placeholder={t(
                  `Optional — ${agent.name} already has standing Instructions. Leave blank to just run those.`,
                  `Optional — ${agent.name} hat bereits Anweisungen hinterlegt. Leer lassen, um einfach damit zu starten.`,
                )}
                className="mt-2 w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50"
              />
              <div className="mt-4 flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setRunPickerOpen(false)}
                  className="rounded-md border border-border px-3 py-2 text-sm text-muted-foreground hover:text-foreground"
                >
                  {t("Cancel", "Abbrechen")}
                </button>
                <button
                  type="button"
                  onClick={submitRun}
                  disabled={runAgent.isPending}
                  className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition hover:opacity-90 disabled:opacity-50"
                >
                  <Play className="h-4 w-4" />
                  {runAgent.isPending ? t("Running…", "Läuft…") : t("Run", "Ausführen")}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      <AgentTabBar tab={tab} onSelect={selectTab} />

      {tab === "overview" && <OverviewTab agent={agent} />}

      {/* The locally started run wins -- it is the one this operator just
          asked for -- but a run started by a schedule or another operator is
          followed too, which is what makes a cron-driven agent watchable at
          all. */}
      {/* A personal agent's runs, files, memory and activity are its owner's
          alone (the API answers each with a 404): anybody else gets the
          notice, and none of these tabs asks for what it would be refused. */}
      {agent.contentHidden && PRIVATE_TABS.has(tab) && <PrivateContentNotice />}

      {tab === "livelog" && !agent.contentHidden && (
        <LiveLog
          agentId={agent.id}
          runId={runId ?? agent.currentRunId ?? null}
          onOpenVersions={() => setTab("versions")}
          onBack={() => selectTab("live")}
        />
      )}

      {tab === "live" && !agent.contentHidden && (
        <LiveTimeline
          key={agent.id}
          agentId={agent.id}
          departmentId={agent.departmentId ?? null}
          promptStarters={agent.promptStarters ?? []}
          paused={!!agent.paused}
        />
      )}

      {tab === "files" && !agent.contentHidden && <WorkspaceFilesPanel agentId={agent.id} />}

      {tab === "config" && (
        <div className="grid gap-4 md:grid-cols-2">
          <div className="md:col-span-2">
            <SupervisorPanel agent={agent} />
          </div>
          <Panel className="p-5">
            <ConfigSectionHeader
              hint={t("agent identity", "Agenten-Identität")}
              title={t("Role", "Rolle")}
              applies="publish"
            />
            <input
              defaultValue={agent.role}
              className="mt-4 w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50"
            />
          </Panel>
          <div className="md:col-span-2">
            <AgentWebSearchPanel agent={agent} mayManage={mayManage} />
          </div>
          <div className="md:col-span-2">
            <AgentTemplateSharingPanel agent={agent} mayManage={mayManage} />
          </div>
          <AssignedModelPanel agent={agent} models={models} mayManage={mayManage} />
          <AgentRuntimePanel
            agentId={agent.id}
            runtimeRef={agent.runtimeRef}
            mayManage={mayManage}
          />
          <AgentTriggerPanel agent={agent} mayManage={mayManage} linkedTrigger={search.trigger} />
          <div className="md:col-span-2">
            <AgentKnowledgeSection
              agentId={agent.id}
              agentName={agent.name}
              mayManage={mayManage}
              allBases={allBases}
              agentKbs={agentKbs}
              deptEnabled={deptEnabled}
            />
          </div>
        </div>
      )}

      {tab === "instructions" && agent.contentHidden && <PrivateContentNotice />}
      {tab === "instructions" && !agent.contentHidden && (
        <AgentInstructionsPanel
          agentId={agent.id}
          agentName={agent.name}
          mission={agent.mission}
          mayManage={mayManage}
        />
      )}

      {tab === "guardrails" && agent.departmentId && (
        <>
          {agent.contentHidden && <PrivateContentNotice />}
          {/* A personal agent's rules are its owner's alone: the API answers
              them with a 404 for anybody else. */}
          {!agent.contentHidden && <AgentRulesPanel agentId={agent.id} mayManage={mayManage} />}
          <AgentConnectionsPanel agent={agent} mayManage={mayManage} />
          <AgentToolAccessPanel
            agentId={agent.id}
            toolKeys={Object.entries(agent.effectiveTools)
              .filter(([, policy]) => policy?.enabled)
              .map(([key]) => key)}
            mayManage={mayManage}
          />
          {/* Nobody decides about somebody else's personal agent. */}
          {!agent.contentHidden && <AgentReleasesPanel agentId={agent.id} />}
        </>
      )}
      {tab === "guardrails" && !agent.departmentId && (
        <Panel className="p-5 text-sm text-muted-foreground">
          {t(
            `${agent.name} is not assigned to a department – tools are defined at the department level.`,
            `${agent.name} ist keiner Abteilung zugeordnet – Tools werden auf Abteilungsebene definiert.`,
          )}
        </Panel>
      )}

      {tab === "memory" && !agent.contentHidden && (
        <AgentMemoryTab agent={agent} mayManage={mayManage} />
      )}

      {tab === "history" && !agent.contentHidden && (
        <AgentRunHistory agentId={agent.id} onOpenVersions={() => setTab("versions")} />
      )}

      {tab === "skills" && (
        <AgentSkillsTab agentId={agent.id} agentName={agent.name} mayManage={mayManage} />
      )}

      {tab === "versions" && agent.contentHidden && <PrivateContentNotice />}
      {tab === "versions" && !agent.contentHidden && (
        <AgentVersionsTab
          agentId={agent.id}
          departmentId={agent.departmentId}
          mayManage={mayManage}
        />
      )}

      {tab === "tests" && agent.contentHidden && <PrivateContentNotice />}
      {tab === "tests" && !agent.contentHidden && (
        <AgentTestsTab agentId={agent.id} mayManage={mayManage} />
      )}

      {tab === "batch" && !agent.contentHidden && (
        <AgentBatchTab
          agentId={agent.id}
          batchId={search.batchId ?? null}
          onBatchChange={(next) =>
            void navigate({
              to: "/agents/$id",
              params: { id: rawId },
              search: { tab: "batch", ...(next ? { batchId: next } : {}) },
              replace: true,
            })
          }
        />
      )}
    </div>
  );
}

/** In place of a tab whose content belongs to a personal agent's owner alone:
 *  the API answers it with a 404, and an empty editor or list would read as
 *  "this agent has no instructions" or "never ran". */
export function PrivateContentNotice({ inline = false }: { inline?: boolean }) {
  const t = useT();
  const words = t(
    "This agent belongs to a member's personal department. Only that member can see its runs, files, memory and activity. You see its state and cost.",
    "Dieser Agent gehört zur persönlichen Abteilung eines Mitglieds. Nur dieses Mitglied sieht seine Läufe, Dateien, Erinnerungen und Aktivitäten. Du siehst Zustand und Kosten.",
  );
  // `inline` inside a panel that already frames it (a trigger, the last action).
  if (inline) return <p className="mt-4 text-sm text-muted-foreground">{words}</p>;
  return <Panel className="p-5 text-sm text-muted-foreground">{words}</Panel>;
}

/** The Config tab's schedule / trigger panel. A personal agent's triggers
 *  (their task text) belong to its owner: anybody else gets the notice, never
 *  an editor that would save into a 404. */
export function AgentTriggerPanel({
  agent,
  mayManage = true,
  linkedTrigger,
}: {
  agent: AgentDetailData;
  mayManage?: boolean;
  linkedTrigger?: string;
}) {
  const t = useT();
  return (
    <Panel className="p-5">
      <ConfigSectionHeader
        hint={t("when this agent runs", "wann dieser Agent läuft")}
        title={t("Schedule / trigger", "Zeitplan / Auslöser")}
        applies="now"
      />
      {agent.contentHidden ? (
        <PrivateContentNotice inline />
      ) : (
        <TriggerEditor
          initial={agent.schedule}
          agentName={agent.name}
          agentId={agent.id}
          mayManage={mayManage}
          linkedTrigger={linkedTrigger}
        />
      )}
    </Panel>
  );
}

/** "Discuss with Copilot" and "Run now" in the page header. Only the owner
 *  acts on a personal agent: for anybody else (`contentHidden`) the API
 *  refuses both, so neither is offered. */
export function AgentStartActions({
  agent,
  running,
  busy,
  onRunNow,
}: {
  agent: AgentDetailData;
  running: boolean;
  busy: boolean;
  onRunNow: () => void;
}) {
  const t = useT();
  // `run:start` for THIS agent's department: tenant-wide, or the owner's seat
  // in a personal department -- the question `POST /agents/{id}/run` asks.
  const mayRun = useMayInDepartment()("run:start", agent.departmentId);
  if (agent.contentHidden) return null;
  return (
    <>
      <DiscussWithCopilot kind="agent" id={agent.id} label={agent.name} />
      {mayRun && (
        <button
          type="button"
          onClick={onRunNow}
          disabled={running || busy}
          title={running ? t("Already running", "Läuft bereits") : undefined}
          className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition hover:brightness-110 glow-teal disabled:cursor-not-allowed disabled:opacity-50"
        >
          <Play className="h-4 w-4" /> {t("Run now", "Jetzt ausführen")}
        </button>
      )}
    </>
  );
}

// Own component (rather than inline in AgentDetail) for the same reason as
// OverviewTab/AgentSkillsTab below: reachable from a test without standing
// up the whole routed page.
export function DeleteAgentButton({
  agent,
  mayManage,
}: {
  agent: AgentDetailData;
  mayManage: boolean;
}) {
  const t = useT();
  const navigate = useNavigate();
  const { confirm, ConfirmDialog } = useConfirm();
  const deleteAgent = useDeleteAgent();

  if (!mayManage) return null;

  async function handleDelete() {
    const ok = await confirm({
      title: t("Delete this agent?", "Diesen Agenten löschen?"),
      description: t(
        `Delete ${agent.name}? Agents with past runs are archived instead and can be restored later; agents with no runs are removed permanently.`,
        `${agent.name} löschen? Agenten mit bisherigen Läufen werden stattdessen archiviert und können später wiederhergestellt werden; Agenten ohne Läufe werden endgültig entfernt.`,
      ),
      confirmLabel: t("Delete", "Löschen"),
      cancelLabel: t("Cancel", "Abbrechen"),
    });
    if (!ok) return;
    deleteAgent.mutate(agent.id, {
      onSuccess: (data) => {
        toast.success(
          data.outcome === "archived"
            ? t("Agent archived", "Agent archiviert")
            : t("Agent deleted", "Agent gelöscht"),
          { description: agent.name },
        );
        navigate({ to: "/agents" });
      },
      onError: () =>
        toast.error(t("Couldn't delete the agent", "Agent konnte nicht gelöscht werden")),
    });
  }

  return (
    <>
      <button
        type="button"
        onClick={handleDelete}
        disabled={deleteAgent.isPending}
        title={t("Delete agent", "Agent löschen")}
        className="inline-flex items-center gap-1.5 rounded-md border border-border px-2.5 py-2 text-sm text-muted-foreground transition hover:border-[color:var(--status-error)]/50 hover:text-[color:var(--status-error)] disabled:cursor-not-allowed disabled:opacity-50"
      >
        <Trash2 className="h-4 w-4" />
      </button>
      {ConfirmDialog}
    </>
  );
}

// Overview tab: real KPI cards (Task 6's useAgentKpis) plus a 30-day run-count
// trend line. Its own component (rather than inline in AgentDetail) so it's
// reachable from a test without standing up the whole routed page -- same
// shape as AssignedModelPanel/AgentConnectionsPanel/SupervisorPanel below.
//
// The trend graph calls useTenantKpis({ agentId, groupBy: "day" }) rather than
// extending useAgentKpis with a groupBy param: Task 6's agent-scoped hook
// signature (dateFrom/dateTo only) is already approved and consumed elsewhere,
// and GET /kpis already supports groupBy for exactly this shape (Task 4) --
// reusing it here needs no backend or Task-6-interface change.
export function OverviewTab({ agent }: { agent: AgentDetailData }) {
  const t = useT();
  const kpis = useAgentKpis(agent.id);
  const trend = useTenantKpis({ agentId: agent.id, groupBy: "day" });
  const trendData =
    trend.data && "rows" in trend.data
      ? trend.data.rows.map((r) => ({ date: r.groupKey, runs: r.runCount }))
      : [];

  return (
    <div className="grid gap-4 md:grid-cols-3">
      <StatCard
        icon={<Repeat className="h-4 w-4" />}
        label={t("Runs", "Runs")}
        value={kpis.data ? String(kpis.data.runCount) : "—"}
      />
      <StatCard
        icon={<Clock className="h-4 w-4" />}
        label={t("Avg. duration", "Ø Dauer")}
        value={formatMs(kpis.data?.totalDurationMs)}
      />
      <StatCard
        icon={<Timer className="h-4 w-4" />}
        label={t("Approval wait", "Approval-Wartezeit")}
        value={formatMs(kpis.data?.approvalWaitMs)}
      />
      <Panel className="p-5 md:col-span-3">
        <div className="mb-2 text-xs uppercase tracking-wider text-muted-foreground">
          {t("Runs, last 30 days", "Runs, letzte 30 Tage")}
        </div>
        <ChartContainer
          className="aspect-auto h-48"
          config={{ runs: { label: t("Runs", "Runs"), color: "var(--primary)" } }}
        >
          <LineChart data={trendData}>
            <CartesianGrid vertical={false} />
            <XAxis dataKey="date" tickLine={false} axisLine={false} />
            <ChartTooltip content={<ChartTooltipContent />} />
            <Line dataKey="runs" stroke="var(--color-runs)" strokeWidth={2} dot={false} />
          </LineChart>
        </ChartContainer>
      </Panel>
      <Panel className="p-5 md:col-span-3">
        <div className="mb-2 text-xs uppercase tracking-wider text-muted-foreground">
          {t("Last action", "Letzte Aktion")}
        </div>
        {agent.contentHidden ? (
          <PrivateContentNotice inline />
        ) : (
          <>
            <p className="text-sm">{agent.lastAction}</p>
            <div className="mt-3 text-xs text-muted-foreground">{agent.lastRun}</div>
          </>
        )}
      </Panel>
      <AgentBoardsSection agentId={agent.id} className="md:col-span-3" />
    </div>
  );
}

// SkillDTO.currentVersionId (backend dto.py) is delivered over the wire but not
// yet declared on the shared Skill type — read it defensively. Null means the
// skill has no published version, so it cannot be assigned.
function skillVersionId(s: Skill): string | null {
  return (s as { currentVersionId?: string | null }).currentVersionId ?? null;
}

// Wraps the existing read-only <KnowledgeAssignment> summary with an
// "Assign knowledge base" button + search modal (mirrors AgentSkillsTab's
// "Assign skill" pattern) -- lets an operator attach a KB directly to this
// agent independent of its department, via the same POST /knowledge/grants
// (useCreateGrant, granteeType="agent") the summary below was already
// wired for but had no entry point to reach (readOnly hid it entirely).
function AgentKnowledgeSection({
  agentId,
  agentName,
  mayManage,
  allBases,
  agentKbs,
  deptEnabled,
}: {
  agentId: string;
  agentName: string;
  mayManage: boolean;
  allBases: KnowledgeBase[];
  agentKbs: string[];
  deptEnabled: string[];
}) {
  const t = useT();
  const createGrant = useCreateGrant();
  const [pickerOpen, setPickerOpen] = useState(false);
  const [search, setSearch] = useState("");

  // Not yet reachable through this agent at all -- already-inherited (dept)
  // or already-granted (agent) bases stay in the read-only summary below,
  // never offered again here.
  const assignable = allBases.filter(
    (kb) => !agentKbs.includes(kb.id) && !deptEnabled.includes(kb.id),
  );
  const searchTerm = search.trim().toLowerCase();
  const filteredAssignable = searchTerm
    ? assignable.filter(
        (kb) =>
          kb.name.toLowerCase().includes(searchTerm) ||
          kb.description.toLowerCase().includes(searchTerm),
      )
    : assignable;

  function assign(kb: KnowledgeBase) {
    createGrant.mutate(
      { kbId: kb.id, granteeType: "agent", granteeId: agentId },
      {
        onSuccess: () => {
          setPickerOpen(false);
          toast.success(t("Knowledge base assigned", "Wissensdatenbank zugewiesen"), {
            description: `${kb.name} → ${agentName}`,
          });
        },
        onError: () =>
          toast.error(
            t("Couldn't assign knowledge base", "Wissensdatenbank konnte nicht zugewiesen werden"),
            { description: kb.name },
          ),
      },
    );
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <ApplyBadge when="recorded" />
        <button
          type="button"
          onClick={() => {
            setSearch("");
            setPickerOpen(true);
          }}
          disabled={!mayManage}
          className="inline-flex shrink-0 items-center gap-2 rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-50"
        >
          <Plus className="h-4 w-4" /> {t("Assign knowledge base", "Wissensdatenbank zuweisen")}
        </button>
      </div>
      <KnowledgeAssignment
        mode="agent"
        bases={allBases}
        agentId={agentId}
        agentName={agentName}
        enabled={agentKbs}
        departmentEnabled={deptEnabled}
        readOnly
      />

      {pickerOpen && (
        <div
          className="fixed inset-0 z-40 grid place-items-center bg-black/60 p-4 backdrop-blur-sm"
          onClick={() => setPickerOpen(false)}
        >
          <div
            className="w-full max-w-lg overflow-hidden rounded-xl border border-border bg-panel shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-border px-5 py-4">
              <div>
                <div className="text-[11px] uppercase tracking-widest text-muted-foreground">
                  {t("Knowledge library", "Wissens-Bibliothek")}
                </div>
                <h2 className="font-serif text-xl">
                  {t("Assign knowledge base", "Wissensdatenbank zuweisen")}
                </h2>
              </div>
              <button
                type="button"
                onClick={() => setPickerOpen(false)}
                className="grid h-8 w-8 place-items-center rounded-md border border-border text-muted-foreground transition hover:text-foreground"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="relative border-b border-border px-5 py-3">
              <Search className="pointer-events-none absolute left-8 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder={t("Search knowledge bases…", "Wissensdatenbanken suchen…")}
                className="w-full rounded-md border border-border bg-background/40 py-2 pl-8 pr-3 text-sm outline-none focus:border-primary/50"
              />
            </div>
            <div className="max-h-[60vh] divide-y divide-border overflow-y-auto">
              {filteredAssignable.length === 0 && (
                <div className="p-6 text-center text-sm text-muted-foreground">
                  {assignable.length === 0
                    ? t(
                        "All knowledge bases are already linked.",
                        "Alle Wissensdatenbanken sind bereits verknüpft.",
                      )
                    : t(
                        "No knowledge bases match your search.",
                        "Keine Wissensdatenbanken passen zur Suche.",
                      )}
                </div>
              )}
              {filteredAssignable.map((kb) => (
                <button
                  key={kb.id}
                  type="button"
                  onClick={() => assign(kb)}
                  disabled={createGrant.isPending}
                  className="flex w-full items-start gap-3 px-5 py-3 text-left transition hover:bg-primary/5 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <BookOpen className="mt-0.5 h-4 w-4 shrink-0 text-primary" />
                  <div className="min-w-0 flex-1">
                    <span className="truncate text-sm font-medium">{kb.name}</span>
                    <p className="mt-0.5 line-clamp-1 text-xs text-muted-foreground">
                      {kb.docs.toLocaleString()} docs · {kb.description}
                    </p>
                  </div>
                  <Plus className="mt-1 h-4 w-4 text-muted-foreground" />
                </button>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function AgentMemoryTab({
  agent,
  mayManage,
}: {
  agent: Pick<AgentDetailData, "id" | "learnFromOutcomes">;
  mayManage: boolean;
}) {
  const t = useT();
  const agentId = agent.id;
  const memory = useAgentMemory(agentId);
  const deleteMemory = useDeleteAgentMemory(agentId);
  const updateMemory = useUpdateAgentMemory(agentId);
  const restore = useAgentMemoryAction(agentId, "restore");
  const accept = useAgentMemoryAction(agentId, "accept");
  const reject = useAgentMemoryAction(agentId, "reject");
  const [busyId, setBusyId] = useState<string | null>(null);

  function handleDelete(recordId: string) {
    setBusyId(recordId);
    deleteMemory.mutate(recordId, {
      onSuccess: () => toast.success(t("Memory deleted", "Erinnerung gelöscht")),
      onError: () =>
        toast.error(t("Couldn't delete memory", "Erinnerung konnte nicht gelöscht werden")),
      onSettled: () => setBusyId(null),
    });
  }

  /** Restore, accept or reject one note, with a toast either way. */
  function decide(action: typeof restore, recordId: string, done: string, failed: string) {
    setBusyId(recordId);
    action.mutate(recordId, {
      onSuccess: () => toast.success(done),
      onError: (error) =>
        toast.error(failed, {
          description: error instanceof Error ? error.message : String(error),
        }),
      onSettled: () => setBusyId(null),
    });
  }

  return (
    <div className="space-y-4">
      <AgentLearningSwitch agent={agent} mayManage={mayManage} />
      <MemoryPanel
        records={memory.data?.records}
        isLoading={memory.isLoading}
        mayManage={mayManage}
        onDelete={handleDelete}
        onEdit={(recordId, content) => updateMemory.mutateAsync({ recordId, content })}
        onRestore={(id) =>
          decide(
            restore,
            id,
            t("Memory restored", "Erinnerung wiederhergestellt"),
            t("Couldn't restore memory", "Erinnerung konnte nicht wiederhergestellt werden"),
          )
        }
        onAccept={(id) =>
          decide(
            accept,
            id,
            t("Lesson accepted", "Lehre übernommen"),
            t("Couldn't accept the lesson", "Lehre konnte nicht übernommen werden"),
          )
        }
        onReject={(id) =>
          decide(
            reject,
            id,
            t("Lesson discarded", "Lehre verworfen"),
            t("Couldn't discard the lesson", "Lehre konnte nicht verworfen werden"),
          )
        }
        busyId={busyId}
        runAgentId={agentId}
        emptyLabel={t(
          "This agent hasn't noted or learned anything yet. What it learns from your feedback shows up here.",
          "Dieser Agent hat sich noch nichts gemerkt. Was er aus deinem Feedback lernt, siehst du hier.",
        )}
      />
    </div>
  );
}

export function AgentSkillsTab({
  agentId,
  agentName,
  mayManage,
}: {
  agentId: string;
  agentName: string;
  mayManage: boolean;
}) {
  const t = useT();
  // Skill-assignment picker for this agent, not a paginated list view.
  const { data: skillsPage } = useSkills({ pageSize: 200 });
  const skills = skillsPage?.items ?? [];
  const { data: agentSkills } = useAgentSkills(agentId);
  const assignSkill = useAssignSkill();
  const unassignSkill = useUnassignSkill();
  const [pickerOpen, setPickerOpen] = useState(false);
  const [search, setSearch] = useState("");

  const assigned = agentSkills ?? [];
  const assignedSkillIds = new Set(assigned.map((a) => a.skillId));
  const assignedSkills = skills.filter((s) => assignedSkillIds.has(s.id));
  const available = skills.filter((s) => !assignedSkillIds.has(s.id));
  const searchTerm = search.trim().toLowerCase();
  const filteredAvailable = searchTerm
    ? available.filter(
        (s) =>
          s.name.toLowerCase().includes(searchTerm) ||
          s.description.toLowerCase().includes(searchTerm),
      )
    : available;

  const assign = (s: Skill) => {
    const versionId = skillVersionId(s);
    if (!versionId) return; // no publishable version → assign is disabled
    setPickerOpen(false);
    // Backend expects a SkillVersion UUID; SkillDTO.currentVersionId carries the
    // current published version (null when the skill has none yet).
    assignSkill.mutate(
      { agentId, skillVersionId: versionId },
      {
        onSuccess: () => {
          toast.success(t("Skill assigned", "Skill zugewiesen"), {
            description: `${s.name} → ${agentName}`,
          });
        },
        onError: () =>
          toast.error(t("Couldn't assign skill", "Skill konnte nicht zugewiesen werden"), {
            description: s.name,
          }),
      },
    );
  };
  // A skill the agent has by itself through its capa: switching it off is an
  // assignment with enabled=false, switching it on again deletes that one.
  const switchAuto = (s: Skill, assignment: SkillAssignment) => {
    if (assignment.enabled) {
      assignSkill.mutate(
        { agentId, skillVersionId: assignment.skillVersionId, enabled: false },
        {
          onSuccess: () =>
            toast(t("Skill turned off for this agent", "Skill für diesen Agenten ausgeschaltet"), {
              description: s.name,
            }),
          onError: () =>
            toast.error(
              t("Couldn't turn the skill off", "Skill konnte nicht ausgeschaltet werden"),
              {
                description: s.name,
              },
            ),
        },
      );
      return;
    }
    if (!assignment.id) return;
    unassignSkill.mutate(
      { agentId, assignmentId: assignment.id },
      {
        onSuccess: () =>
          toast(t("Skill turned on for this agent", "Skill für diesen Agenten eingeschaltet"), {
            description: s.name,
          }),
        onError: () =>
          toast.error(t("Couldn't turn the skill on", "Skill konnte nicht eingeschaltet werden"), {
            description: s.name,
          }),
      },
    );
  };
  const remove = (s: Skill) => {
    const assignment = assigned.find((a) => a.skillId === s.id);
    if (!assignment?.id) return;
    unassignSkill.mutate(
      { agentId, assignmentId: assignment.id },
      {
        onSuccess: () => toast(t("Skill removed", "Skill entfernt"), { description: s.name }),
        onError: () =>
          toast.error(t("Couldn't remove skill", "Skill konnte nicht entfernt werden"), {
            description: s.name,
          }),
      },
    );
  };

  return (
    <div className="space-y-4">
      <Panel className="p-5">
        <div className="flex items-start justify-between gap-4">
          <div>
            <h3 className="font-serif text-lg">{t("Assigned skills", "Zugewiesene Skills")}</h3>
            <ApplyBadge when="recorded" className="mt-1" />
            <p className="mt-1 text-sm text-muted-foreground">
              {t(
                `${agentName} is composed of a role plus the skills below. Each skill brings its own tools, knowledge and guardrails.`,
                `${agentName} besteht aus einer Rolle plus den folgenden Skills. Jeder Skill bringt eigene Tools, Wissen und Guardrails mit.`,
              )}
            </p>
          </div>
          <button
            type="button"
            onClick={() => {
              setSearch("");
              setPickerOpen(true);
            }}
            disabled={!mayManage}
            className="inline-flex shrink-0 items-center gap-2 rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-50"
          >
            <Plus className="h-4 w-4" /> {t("Assign skill", "Skill zuweisen")}
          </button>
        </div>
      </Panel>

      {assignedSkills.length === 0 && (
        <Panel className="p-8 text-center text-sm text-muted-foreground">
          {t(
            "No skills assigned yet. Click ‘Assign skill’ to compose this agent.",
            "Noch keine Skills zugewiesen. Klicke ‚Skill zuweisen‘, um diesen Agenten zusammenzustellen.",
          )}
        </Panel>
      )}

      <div className="grid gap-3 md:grid-cols-2">
        {assignedSkills.map((s) => {
          const assignment = assigned.find((a) => a.skillId === s.id);
          const auto = assignment?.auto ? assignment : undefined;
          return (
            <Panel key={s.id} className={cn("p-4", auto && !auto.enabled && "opacity-70")}>
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <Sparkles className="h-4 w-4 text-primary" />
                    <h4 className="truncate font-medium">{s.name}</h4>
                    <span className="rounded-full border border-border px-1.5 py-0.5 text-[10px] uppercase tracking-wider text-muted-foreground">
                      v{s.version}
                    </span>
                  </div>
                  {auto && (
                    <div className="mt-1 flex flex-wrap items-center gap-1.5">
                      <span className="rounded-full border border-primary/40 bg-primary/5 px-1.5 py-0.5 text-[10px] text-primary">
                        {t(
                          `Automatic via ${auto.capa ?? ""}`,
                          `Automatisch über ${auto.capa ?? ""}`,
                        )}
                      </span>
                      {!auto.enabled && (
                        <span className="rounded-full border border-border px-1.5 py-0.5 text-[10px] text-muted-foreground">
                          {t("Off for this agent", "Für diesen Agenten aus")}
                        </span>
                      )}
                    </div>
                  )}
                  <p className="mt-1 text-xs text-muted-foreground line-clamp-2">{s.description}</p>
                  <div className="mt-2 flex flex-wrap gap-1">
                    {s.tools.slice(0, 4).map((tool) => (
                      <span
                        key={tool}
                        className="inline-flex items-center gap-1 rounded border border-border bg-background/50 px-1.5 py-0.5 text-[10px] text-muted-foreground"
                      >
                        <Wrench className="h-2.5 w-2.5" /> {tool}
                      </span>
                    ))}
                  </div>
                </div>
                {auto ? (
                  <button
                    type="button"
                    onClick={() => switchAuto(s, auto)}
                    disabled={!mayManage}
                    className="shrink-0 rounded-md border border-border px-2 py-1 text-xs text-muted-foreground transition hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    {auto.enabled
                      ? t("Turn off for this agent", "Für diesen Agenten ausschalten")
                      : t("Turn on for this agent", "Für diesen Agenten einschalten")}
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={() => remove(s)}
                    aria-label={t("Remove", "Entfernen")}
                    className="grid h-7 w-7 shrink-0 place-items-center rounded-md border border-border text-muted-foreground transition hover:border-[color:var(--status-error)] hover:text-[color:var(--status-error)]"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                )}
              </div>
            </Panel>
          );
        })}
      </div>

      {pickerOpen && (
        <div
          className="fixed inset-0 z-40 grid place-items-center bg-black/60 p-4 backdrop-blur-sm"
          onClick={() => setPickerOpen(false)}
        >
          <div
            className="w-full max-w-lg overflow-hidden rounded-xl border border-border bg-panel shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-border px-5 py-4">
              <div>
                <div className="text-[11px] uppercase tracking-widest text-muted-foreground">
                  {t("Skill library", "Skill-Bibliothek")}
                </div>
                <h2 className="font-serif text-xl">{t("Assign skill", "Skill zuweisen")}</h2>
              </div>
              <button
                type="button"
                onClick={() => setPickerOpen(false)}
                className="grid h-8 w-8 place-items-center rounded-md border border-border text-muted-foreground transition hover:text-foreground"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="relative border-b border-border px-5 py-3">
              <Search className="pointer-events-none absolute left-8 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder={t("Search skills…", "Skills durchsuchen…")}
                className="w-full rounded-md border border-border bg-background/40 py-2 pl-8 pr-3 text-sm outline-none focus:border-primary/50"
              />
            </div>
            <div className="max-h-[60vh] divide-y divide-border overflow-y-auto">
              {filteredAvailable.length === 0 && (
                <div className="p-6 text-center text-sm text-muted-foreground">
                  {available.length === 0
                    ? t("All skills already assigned.", "Alle Skills bereits zugewiesen.")
                    : t("No skills match your search.", "Keine Skills passen zur Suche.")}
                </div>
              )}
              {filteredAvailable.map((s) => {
                const noVersion = !skillVersionId(s);
                return (
                  <button
                    key={s.id}
                    type="button"
                    onClick={() => assign(s)}
                    disabled={noVersion}
                    className={cn(
                      "flex w-full items-start gap-3 px-5 py-3 text-left transition",
                      noVersion ? "cursor-not-allowed opacity-50" : "hover:bg-primary/5",
                    )}
                  >
                    <Sparkles className="mt-0.5 h-4 w-4 shrink-0 text-primary" />
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2">
                        <span className="truncate text-sm font-medium">{s.name}</span>
                        <span className="text-[10px] uppercase tracking-wider text-muted-foreground">
                          v{s.version}
                        </span>
                        {noVersion && (
                          <span className="rounded-full border border-border px-1.5 py-0.5 text-[9px] uppercase tracking-wider text-muted-foreground">
                            {t("no version", "keine Version")}
                          </span>
                        )}
                      </div>
                      <p className="mt-0.5 line-clamp-1 text-xs text-muted-foreground">
                        {s.description}
                      </p>
                    </div>
                    <Plus className="mt-1 h-4 w-4 text-muted-foreground" />
                  </button>
                );
              })}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function Toggle({ on, onChange }: { on: boolean; onChange: (v: boolean) => void }) {
  return (
    <button
      onClick={() => onChange(!on)}
      className={cn(
        "relative h-5 w-9 rounded-full border transition",
        on ? "border-primary bg-primary/40" : "border-border bg-background/40",
      )}
      aria-pressed={on}
    >
      <span
        className={cn(
          "absolute top-0.5 h-3.5 w-3.5 rounded-full transition-all",
          on
            ? "left-4 bg-primary shadow-[0_0_10px_var(--primary)]"
            : "left-0.5 bg-muted-foreground",
        )}
      />
    </button>
  );
}

// ---------- Guardrails / tool narrowing ----------

// The agent's Assigned-LLM panel. Its own component (rather than inline in
// AgentDetail) so the subscription risk badge below is reachable from a test
// without standing up the whole routed page -- same shape as AgentConnectionsPanel
// and AgentRuntimePanel next door.
export function AssignedModelPanel({
  agent,
  models,
  mayManage,
}: {
  agent: AgentDetailData;
  models: ModelDTO[];
  mayManage: boolean;
}) {
  const t = useT();
  const switchModel = useSwitchAgentModel();
  const assigned = models.find((model) => model.id === agent.modelConfigId);
  const assignedIsAuto = !!assigned && isAutoProvider(assigned.provider);
  // Only a model that can think receives a level or an effort (spec §5).
  // An older backend does not send the flag: keep the old rule there.
  const showEffort =
    !!assigned &&
    !assignedIsAuto &&
    (assigned.supportsReasoning ?? assigned.provider === "anthropic");
  const showRawParams = !!assigned && supportsRawParams(assigned.provider);

  const [temperature, setTemperature] = useState(
    agent.temperature != null ? String(agent.temperature) : "",
  );
  const [maxTokens, setMaxTokens] = useState(
    agent.maxTokens != null ? String(agent.maxTokens) : "",
  );
  const [effort, setEffort] = useState(agent.effort ?? "");
  const [rawParams, setRawParams] = useState<RawParamPair[]>(() => extraToPairs(agent.extra));
  const [maxSteps, setMaxSteps] = useState(agent.maxSteps != null ? String(agent.maxSteps) : "");
  const [maxRunTokens, setMaxRunTokens] = useState(
    agent.maxRunTokens != null ? String(agent.maxRunTokens) : "",
  );
  // Route param change remounts this whole page in the common case, but
  // nothing here guarantees it -- a prior bug in this exact codebase (the
  // Chat window carrying a previous agent's session across a switch) showed
  // that assumption can quietly fail. Sync local edit state to the loaded
  // agent explicitly instead of trusting a remount to reset it.
  useEffect(() => {
    setTemperature(agent.temperature != null ? String(agent.temperature) : "");
    setMaxTokens(agent.maxTokens != null ? String(agent.maxTokens) : "");
    setEffort(agent.effort ?? "");
    setRawParams(extraToPairs(agent.extra));
    setMaxSteps(agent.maxSteps != null ? String(agent.maxSteps) : "");
    setMaxRunTokens(agent.maxRunTokens != null ? String(agent.maxRunTokens) : "");
    // agent.extra is a fresh object reference on every fetch; depending on it
    // directly would re-run this on every render and clobber in-progress
    // edits, so this re-syncs on agent identity (agent.id) instead.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    agent.id,
    agent.temperature,
    agent.maxTokens,
    agent.effort,
    agent.maxSteps,
    agent.maxRunTokens,
  ]);

  function saveSamplingOverrides() {
    if (!agent.modelConfigId) return;
    const trimmedTemp = temperature.trim();
    const parsedTemp = trimmedTemp ? Number(trimmedTemp) : null;
    if (parsedTemp !== null && !Number.isFinite(parsedTemp)) {
      toast.error(t("Temperature must be a number", "Temperatur muss eine Zahl sein"));
      return;
    }
    const trimmedTokens = maxTokens.trim();
    const parsedTokens = trimmedTokens ? Number(trimmedTokens) : null;
    if (parsedTokens !== null && (!Number.isInteger(parsedTokens) || parsedTokens < 1)) {
      toast.error(
        t(
          "Max tokens must be a positive whole number",
          "Max. Tokens muss eine positive Ganzzahl sein",
        ),
      );
      return;
    }
    const trimmedSteps = maxSteps.trim();
    const parsedSteps = trimmedSteps ? Number(trimmedSteps) : null;
    if (parsedSteps !== null && (!Number.isInteger(parsedSteps) || parsedSteps < 1)) {
      toast.error(
        t(
          "Max steps must be a positive whole number",
          "Max. Steps muss eine positive Ganzzahl sein",
        ),
      );
      return;
    }
    const trimmedRunTokens = maxRunTokens.trim();
    const parsedRunTokens = trimmedRunTokens ? Number(trimmedRunTokens) : null;
    if (parsedRunTokens !== null && (!Number.isInteger(parsedRunTokens) || parsedRunTokens < 1)) {
      toast.error(
        t(
          "The token limit per run must be a positive whole number",
          "Das Token-Limit pro Lauf muss eine positive Ganzzahl sein",
        ),
      );
      return;
    }
    switchModel.mutate(
      {
        agentId: agent.id,
        modelConfigId: agent.modelConfigId,
        temperature: parsedTemp,
        maxTokens: parsedTokens,
        // Never send an override for a field this model doesn't expose --
        // switching to a model that cannot think must not silently wipe an
        // effort value the operator can no longer even see to restore.
        effort: showEffort ? effort.trim() || null : undefined,
        extra: showRawParams ? (pairsToExtra(rawParams) ?? null) : undefined,
        maxSteps: parsedSteps,
        maxRunTokens: parsedRunTokens,
      },
      {
        onSuccess: () =>
          toast.success(t("Sampling settings saved", "Sampling-Einstellungen gespeichert")),
        onError: (error) => toast.error(error.message),
      },
    );
  }

  return (
    <Panel className="p-5">
      <ConfigSectionHeader
        hint={t("reasoning engine", "Denkmaschine")}
        title={t("Assigned LLM", "Zugewiesenes LLM")}
        applies="publish"
      />
      {/* Third of the three surfaces the design's Global Constraints name for
          this badge (provider tile, models table row, agent detail). It sits
          beside the select rather than inside it -- an <option> cannot hold
          markup -- and labels what THIS agent is actually assigned, which is
          the fact that matters on this page. */}
      {assigned?.provider === SUBSCRIPTION_PROVIDER && (
        <div className="mt-3">
          <SubscriptionRiskBadge />
        </div>
      )}
      {assignedIsAuto && (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <AutoRouterBadge />
          {agent.autoRouterAffinityTier && (
            <span className="text-[11px] text-muted-foreground">
              {t(
                `Uses ${agent.autoRouterAffinityTier} (affinity)`,
                `Nutzt ${agent.autoRouterAffinityTier} (Affinity)`,
              )}
            </span>
          )}
        </div>
      )}
      <select
        className="mt-4 w-full rounded-md border border-border bg-background/30 px-3 py-2 text-sm outline-none focus:border-primary/50 disabled:cursor-not-allowed disabled:opacity-60"
        value={agent.modelConfigId ?? ""}
        disabled={!mayManage || switchModel.isPending || models.length === 0}
        aria-label={t("Assigned LLM", "Zugewiesenes LLM")}
        onChange={(event) => {
          const modelConfigId = event.target.value;
          if (!modelConfigId || modelConfigId === agent.modelConfigId) return;
          switchModel.mutate(
            { agentId: agent.id, modelConfigId },
            {
              onSuccess: () => toast.success(t("Model updated", "Modell aktualisiert")),
              onError: (error) => toast.error(error.message),
            },
          );
        }}
      >
        <option value="" disabled>
          {t("Select a model", "Modell auswählen")}
        </option>
        {/* A speech model never runs an agent (spec 2026-11-27 §9). */}
        {chatModels(models).map((model) => (
          <option key={model.id} value={model.id}>
            {modelAssignmentLabel(model)}
          </option>
        ))}
      </select>
      <p className="mt-2 text-[11px] text-muted-foreground">
        {t(
          "Changing the model takes effect for the next run. Manage model configurations under Models.",
          "Die Änderung gilt für den nächsten Lauf. Modellkonfigurationen verwaltest du unter Modelle.",
        )}
        {!mayManage &&
          ` ${t("Your role does not include agent:manage, so this assignment is read-only for you.", "Deine Rolle enthält agent:manage nicht, deshalb ist diese Zuweisung für dich schreibgeschützt.")}`}
      </p>

      {agent.modelConfigId && (
        <div className="mt-5 border-t border-border pt-4">
          <ConfigSectionHeader
            hint={t("per-agent, optional", "pro Agent, optional")}
            title={t("Sampling overrides", "Sampling-Overrides")}
          />
          <p className="mt-1 text-[11px] text-muted-foreground">
            {t(
              "Blank fields inherit this agent's assigned model's own setting.",
              "Leere Felder übernehmen die Einstellung des zugewiesenen Modells.",
            )}
          </p>
          <div className="mt-3 grid grid-cols-2 gap-3">
            <label className="block">
              <span className="mb-1 block text-[10px] uppercase tracking-widest text-muted-foreground">
                {t("Temperature", "Temperatur")}
              </span>
              <input
                type="text"
                inputMode="decimal"
                placeholder={t("Inherited", "Geerbt")}
                value={temperature}
                disabled={!mayManage}
                onChange={(e) => setTemperature(e.target.value)}
                className="w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50 disabled:cursor-not-allowed disabled:opacity-60"
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-[10px] uppercase tracking-widest text-muted-foreground">
                {t("Answer limit per step (tokens)", "Antwortlimit pro Schritt (Token)")}
              </span>
              <input
                type="text"
                inputMode="numeric"
                placeholder={t("Inherited", "Geerbt")}
                value={maxTokens}
                disabled={!mayManage}
                onChange={(e) => setMaxTokens(e.target.value)}
                className="w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50 disabled:cursor-not-allowed disabled:opacity-60"
              />
            </label>
            {showEffort && (
              <div className="col-span-2 block">
                <label
                  htmlFor="agent-effort"
                  className="mb-1 block text-[10px] uppercase tracking-widest text-muted-foreground"
                >
                  {t("Effort", "Denkaufwand")}
                </label>
                <EffortField
                  id="agent-effort"
                  key={agent.id}
                  value={effort}
                  onChange={setEffort}
                  emptyLabel={t("Inherited", "Geerbt")}
                  disabled={!mayManage}
                />
              </div>
            )}
          </div>
          <p className="mt-2 text-[11px] text-muted-foreground">
            {t(
              "The answer limit caps how long one answer of the model may be -- it is not a budget for the run. Every step sends the whole conversation again (instructions, skills, the tool list and every earlier result), so a run uses far more tokens than this. To cap a run, set a token limit per run below.",
              "Das Antwortlimit begrenzt, wie lang eine einzelne Antwort des Modells sein darf -- es ist kein Budget für den Lauf. Jeder Schritt schickt das ganze Gespräch erneut (Anweisungen, Skills, die Tool-Liste und alle bisherigen Ergebnisse), daher verbraucht ein Lauf weit mehr Token. Um einen Lauf zu begrenzen, setze unten ein Token-Limit pro Lauf.",
            )}
          </p>
          {showRawParams && (
            <div className="mt-3">
              <RawParamsEditor pairs={rawParams} onChange={setRawParams} disabled={!mayManage} />
            </div>
          )}
          <div className="mt-3 border-t border-border pt-3">
            <label className="block max-w-[calc(50%-0.375rem)]">
              <span className="mb-1 block text-[10px] uppercase tracking-widest text-muted-foreground">
                {t("Max steps per run", "Max. Steps pro Lauf")}
              </span>
              <input
                type="text"
                inputMode="numeric"
                placeholder={t("Framework default", "Framework-Standard")}
                value={maxSteps}
                disabled={!mayManage}
                onChange={(e) => setMaxSteps(e.target.value)}
                className="w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50 disabled:cursor-not-allowed disabled:opacity-60"
              />
            </label>
            <p className="mt-1 text-[11px] text-muted-foreground">
              {t(
                "How many tool-using steps this agent may take in one run before it stops. Blank inherits the framework default (currently high, not unlimited).",
                "Wie viele Tool-Schritte dieser Agent pro Lauf ausführen darf, bevor er stoppt. Leer übernimmt den Framework-Standard (aktuell hoch, aber nicht unbegrenzt).",
              )}
            </p>
            <label className="mt-3 block max-w-[calc(50%-0.375rem)]">
              <span className="mb-1 block text-[10px] uppercase tracking-widest text-muted-foreground">
                {t("Token limit per run", "Token-Limit pro Lauf")}
              </span>
              <input
                type="text"
                inputMode="numeric"
                aria-label={t("Token limit per run", "Token-Limit pro Lauf")}
                placeholder={t("Framework default", "Framework-Standard")}
                value={maxRunTokens}
                disabled={!mayManage}
                onChange={(e) => setMaxRunTokens(e.target.value)}
                className="w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50 disabled:cursor-not-allowed disabled:opacity-60"
              />
            </label>
            <p className="mt-1 text-[11px] text-muted-foreground">
              {t(
                "Input and output tokens over every step of one run. The run stops before the next step once it has used this many. A run also stops when it keeps making the same call with the same arguments. Blank inherits the framework default (no limit unless the operator set one).",
                "Eingabe- und Ausgabe-Token über alle Schritte eines Laufs. Der Lauf stoppt vor dem nächsten Schritt, sobald er so viele verbraucht hat. Ein Lauf stoppt außerdem, wenn er immer wieder denselben Aufruf mit denselben Argumenten macht. Leer übernimmt den Framework-Standard (ohne Limit, sofern der Betreiber keins gesetzt hat).",
              )}
            </p>
          </div>
          {mayManage && (
            <button
              type="button"
              onClick={saveSamplingOverrides}
              disabled={switchModel.isPending}
              className="mt-3 inline-flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-xs font-medium text-foreground transition hover:bg-accent disabled:opacity-50"
            >
              {t("Save sampling settings", "Sampling-Einstellungen speichern")}
            </button>
          )}
        </div>
      )}
    </Panel>
  );
}

// The agent's tool-access + guardrails panel, merged into one table on
// The agent's connections: which it has (on/off) and through which login.
// Assignment only -- what it may do on them is its rules ("Was darf er?",
// `AgentRulesPanel`). Persists via PUT /agents/{id}/narrowing with one
// `{enabled, connection_id}` entry per connection (the backend refuses any
// guardrail field there, `guardrails_moved`), rebuilt from the agent's
// effective tools so a save never drops a connection it does not edit.
export function AgentConnectionsPanel({
  agent,
  mayManage,
}: {
  agent: AgentDetailData;
  mayManage: boolean;
}) {
  const t = useT();
  const update = useUpdateNarrowing(agent.id);
  const logins = useMcpLogins();
  const { data: connections = [] } = useMcpConnections();
  const [pickerOpen, setPickerOpen] = useState(false);
  const [connectOpen, setConnectOpen] = useState(false);
  // The login an agent uses for a tool is its fixed access (the same row
  // the access setting writes), never a pinned connection.
  const access = useAgentToolAccess(agent.id);
  const setAccess = useSetAgentToolAccess(agent.id);
  const resetAccess = useResetAgentToolAccess(agent.id);
  // A tool backed by an app (Email, Odoo, ...) picks from the person's own
  // logins and the organisation's, like the hire wizard; only a custom
  // connection without an app keeps the organisation-only picker.
  const mayTools = useMay();
  const { data: integrationList = [] } = useIntegrations();
  const integrationByKey = new Map(integrationList.map((i) => [i.toolKey, i] as const));
  const { data: myPersonal } = useMyPersonalDepartment(mayTools("department:own"));
  const inMyPersonal = !!myPersonal?.department && myPersonal.department.id === agent.departmentId;
  const frame = agent.departmentFrameTools;
  const effective = agent.effectiveTools;
  const frameKeys = Object.keys(frame).filter((k) => frame[k]?.enabled);
  const agentOnlyKeys = Object.keys(effective).filter((k) => !(k in frame));
  const allKeys = [...frameKeys, ...agentOnlyKeys];
  const connectionByName = new Map(connections.map((c) => [c.name, c] as const));
  // Only logins this agent's own department could use: tenant-wide
  // (departmentId === null) plus ones scoped to this agent's department.
  const loginsByKey: Record<string, McpLoginDTO[]> = {};
  for (const login of logins.data ?? []) {
    if (login.departmentId !== null && login.departmentId !== agent.departmentId) continue;
    (loginsByKey[login.name] ??= []).push(login);
  }
  const addableNames = Array.from(new Set(connections.map((c) => c.name))).filter(
    (name) => !allKeys.includes(name) && !(name in frame),
  );

  const isOn = (key: string) => !!effective[key]?.enabled;

  function persist(key: string, enabled: boolean) {
    update.mutate(
      { narrowing: { tools: toolNarrowing(agent, key, enabled) } },
      {
        onSuccess: () =>
          toast.success(t("Connections saved", "Verbindungen gespeichert"), {
            description: agent.name,
          }),
        onError: (error) => toast.error(describeGuardrailSaveError(error, t)),
      },
    );
  }

  const heading = t("Connections", "Verbindungen");
  return (
    <section aria-label={heading}>
      <Panel className="p-5">
        <ConfigSectionHeader
          hint={t("which systems it uses", "welche Systeme er nutzt")}
          title={heading}
          applies="publish"
        />
        <p className="mt-1 text-sm text-muted-foreground">
          {t(
            'What it may do there is set under "What may it do?".',
            "Was er dort darf, legst du unter „Was darf er?“ fest.",
          )}
        </p>
        {allKeys.length === 0 && (
          <div className="mt-3 flex flex-col items-center gap-3 rounded-md border border-dashed border-border/70 bg-background/30 p-5 text-center">
            <p className="text-sm font-medium">
              {t("This agent doesn't use a system yet", "Dieser Agent nutzt noch kein System")}
            </p>
            {mayManage && (
              <Button size="sm" onClick={() => setConnectOpen(true)}>
                <Plug />
                {t("Connect a system", "System verbinden")}
              </Button>
            )}
          </div>
        )}
        <div
          className={cn(
            "mt-3 divide-y divide-border/60 rounded-md border border-border",
            allKeys.length === 0 && "hidden",
          )}
        >
          {allKeys.map((key) => {
            const integration = integrationByKey.get(key);
            const connection = connectionByName.get(key);
            const fixed = (access.data ?? []).find((a) => a.toolKey === key && a.mode === "fixed");
            const pickedCredentialId =
              fixed?.credentialId ??
              (loginsByKey[key] ?? []).find((l) => l.id === effective[key]?.connectionId)
                ?.credentialId ??
              "";
            const loginPicker =
              integration && mayManage ? (
                <LoginSelect
                  service={{
                    integration: integration.name,
                    kind: integration.kind,
                    credentialType: integration.credentialType,
                    provider: integration.provider,
                  }}
                  departmentId={agent.departmentId ?? ""}
                  personal={inMyPersonal}
                  agentId={agent.id}
                  value={fixed?.credentialId ?? fixed?.oauthConnectionId ?? pickedCredentialId}
                  fallback={
                    fixed?.targetLabel
                      ? {
                          label: fixed.targetOwnerName
                            ? `${fixed.targetLabel} (${fixed.targetOwnerName})`
                            : fixed.targetLabel,
                          // Another member's own account carries their name, no tag.
                          owner: fixed.targetOwnerName ? undefined : ("organisation" as const),
                        }
                      : null
                  }
                  ariaLabel={t(`Login for ${integration.label}`, `Zugang für ${integration.label}`)}
                  onClear={fixed ? () => void resetAccess.mutateAsync(key) : undefined}
                  onChange={async (id, owner) => {
                    try {
                      await setAccess.mutateAsync({
                        toolKey: key,
                        body: {
                          mode: "fixed",
                          ...(integration.kind === "oauth"
                            ? { oauthConnectionId: id }
                            : { credentialId: id }),
                          // The person picks their own account for this agent.
                          ...(owner === "me" ? { confirmShare: true } : {}),
                        },
                      });
                    } catch (err) {
                      toast.error(
                        t(
                          "Could not link this credential",
                          "Anmeldedaten konnten nicht verknüpft werden",
                        ),
                        {
                          description: loginForAnotherAgent(err)
                            ? t(
                                "This login belongs to another agent alone. Connect a new one for this agent.",
                                "Dieser Zugang gehört allein einem anderen Agenten. Verbinde einen neuen für diesen Agenten.",
                              )
                            : err instanceof Error
                              ? err.message
                              : String(err),
                        },
                      );
                    }
                  }}
                />
              ) : connection?.credentialType && mayManage ? (
                <CredentialPicker
                  credentialType={connection.credentialType}
                  value={pickedCredentialId}
                  onChange={async (credentialId) => {
                    try {
                      if (!credentialId) {
                        if (fixed) await resetAccess.mutateAsync(key);
                        return;
                      }
                      await setAccess.mutateAsync({
                        toolKey: key,
                        body: { mode: "fixed", credentialId },
                      });
                    } catch (err) {
                      toast.error(
                        t(
                          "Could not link this credential",
                          "Anmeldedaten konnten nicht verknüpft werden",
                        ),
                        { description: err instanceof Error ? err.message : String(err) },
                      );
                    }
                  }}
                />
              ) : undefined;
            return (
              <div key={key} className="flex flex-wrap items-center gap-3 px-3 py-2.5">
                <Switch
                  checked={isOn(key)}
                  disabled={!mayManage || update.isPending}
                  onCheckedChange={(next) => persist(key, next)}
                  aria-label={key}
                />
                <span className="min-w-0 flex-1 truncate text-sm font-medium">{key}</span>
                {agentOnlyKeys.includes(key) && (
                  <span className="rounded-full border border-primary/40 bg-primary/10 px-2 py-0.5 text-[11px] text-primary">
                    {t("This agent only", "Nur dieser Agent")}
                  </span>
                )}
                {isOn(key) && loginPicker && <div className="min-w-[12rem]">{loginPicker}</div>}
              </div>
            );
          })}
        </div>
        {mayManage && (
          <div className="mt-3 flex flex-wrap items-center gap-2">
            {allKeys.length > 0 && (
              <Button size="sm" onClick={() => setConnectOpen(true)}>
                <Plug />
                {t("Connect a system", "System verbinden")}
              </Button>
            )}
            <button
              type="button"
              onClick={() => setPickerOpen(true)}
              disabled={addableNames.length === 0}
              className="inline-flex items-center gap-1.5 rounded-md border border-border bg-background/40 px-2.5 py-1.5 text-xs font-medium text-foreground transition hover:bg-background/70 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <Plus className="h-3.5 w-3.5" /> {t("Add tool", "Tool hinzufügen")}
            </button>
          </div>
        )}
        {mayManage && (
          <SystemConnectDialog
            open={connectOpen}
            onOpenChange={setConnectOpen}
            context={{ agentId: agent.id, departmentId: agent.departmentId ?? undefined }}
            defaultScope="agent"
            inUse={(entry) => isOn(entry.toolKey)}
            // Turning the tool on for this agent is its own step (R16): if
            // it fails, the login and binding stay and a second pick retries.
            onConnected={(result) => persist(result.toolKey, true)}
            onPickConnected={(entry) => {
              if (!isOn(entry.toolKey)) persist(entry.toolKey, true);
            }}
          />
        )}
        {pickerOpen && (
          <AddToolPicker
            addableNames={addableNames}
            connections={connections}
            departmentId={agent.departmentId}
            agentId={agent.id}
            onAdd={(name) => {
              persist(name, true);
              setPickerOpen(false);
            }}
            onClose={() => setPickerOpen(false)}
          />
        )}
      </Panel>
    </section>
  );
}

// ---------- Supervisor ("Teamleiter") ----------

function SupervisorPanel({ agent }: { agent: AgentDetailData }) {
  const t = useT();
  const { data: backendSup } = useAgentSupervisor(agent.id);
  const setSupervisor = useSetAgentSupervisor();
  // Supervisor-candidate picker over the whole tenant, not a paginated list
  // view.
  const { data: allAgentsPage } = useAgents({ pageSize: 200 });
  const allAgents = allAgentsPage?.items ?? [];
  // Candidate supervisors = other agents in the same department (real data).
  const candidates = allAgents.filter(
    (a) => agent.departmentId != null && a.departmentId === agent.departmentId && a.id !== agent.id,
  );
  const [value, setValue] = useState<string>("auto");
  const [interventions, setInterventions] = useState({
    watchReasoning: true,
    driftGuard: true,
    roleAudit: true,
    weeklyReport: false,
  });

  // Sync from the backend supervision assignment once loaded.
  useEffect(() => {
    if (backendSup?.supervisorAgentId) setValue(`agent:${backendSup.supervisorAgentId}`);
    if (backendSup) setInterventions((i) => ({ ...i, driftGuard: backendSup.driftGuard }));
  }, [backendSup?.supervisorAgentId, backendSup?.driftGuard, backendSup]);

  const current = resolveSupervisor(value, candidates);

  function persist(next: string, driftGuard: boolean) {
    const supervisorAgentId = next.startsWith("agent:") ? next.slice("agent:".length) : null;
    setSupervisor.mutate({ agentId: agent.id, supervisorAgentId, driftGuard });
  }

  function onChange(next: string) {
    setValue(next);
    const resolved = resolveSupervisor(next, candidates);
    persist(next, interventions.driftGuard);
    toast.success(t("Supervisor updated", "Vorgesetzter aktualisiert"), {
      description:
        resolved.kind === "agent"
          ? `${agent.name} → ${resolved.agent.name}`
          : `${agent.name} → ${t("Human oversight", "Menschliche Aufsicht")}`,
    });
  }

  return (
    <Panel className="relative overflow-hidden p-5">
      <div
        className="pointer-events-none absolute inset-0"
        style={{
          background: `radial-gradient(ellipse at top right, color-mix(in oklab, ${agent.avatarColor} 12%, transparent), transparent 65%)`,
        }}
      />
      <div className="relative">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <div className="text-[10px] uppercase tracking-widest text-muted-foreground">
              {t("Team lead · oversight", "Teamleiter · Aufsicht")}
            </div>
            <h3 className="font-serif text-lg">
              {t("Who watches the thinking of", "Wer überwacht das Denken von")}{" "}
              <span style={{ color: agent.avatarColor }}>{agent.name}</span>?
            </h3>
            {/* Not part of a version: the supervisor is its own setting. */}
            <ApplyBadge when="now" className="mt-1" />
            <p className="mt-1 max-w-xl text-xs text-muted-foreground">
              {t(
                "The team lead observes reasoning traces and daily behavior to prevent role drift — separate from human-in-the-loop approvals, which stay off-agent.",
                "Der Teamleiter beobachtet Denkspuren und tägliches Verhalten, um Rollen-Drift zu verhindern — getrennt von Human-in-the-Loop-Approvals, die weiterhin off-agent bleiben.",
              )}
            </p>
          </div>
          <span className="rounded-full border border-border bg-background/40 px-2 py-1 text-[11px] text-muted-foreground">
            {current.kind === "agent"
              ? current.source === "department-lead"
                ? t("via department lead", "über Abteilungsleiter")
                : t("explicit", "explizit")
              : t("human reviewer", "menschlicher Reviewer")}
          </span>
        </div>

        <div
          className="mt-4 rounded-xl border-2 border-dashed p-4"
          style={{
            borderColor: `color-mix(in oklab, ${agent.avatarColor} 45%, transparent)`,
            background: `color-mix(in oklab, ${agent.avatarColor} 6%, transparent)`,
          }}
        >
          <div className="flex flex-wrap items-center gap-3">
            <SupervisorChip supervisor={current} />
            <span className="text-[11px] text-muted-foreground">
              {t("supervises →", "beaufsichtigt →")}
            </span>
            <div className="flex items-center gap-2 rounded-md border border-border bg-background/60 px-2 py-1.5 text-xs">
              <AgentAvatar seed={agent.id} size={20} title={agent.name} />
              <span className="font-medium text-foreground">{agent.name}</span>
              <span className="text-muted-foreground">· {agent.role}</span>
            </div>
          </div>

          <div className="mt-4 grid gap-3 md:grid-cols-[minmax(0,1fr)_minmax(0,1.2fr)]">
            <div>
              <div className="text-[10px] uppercase tracking-widest text-muted-foreground">
                {t("Assign supervisor", "Vorgesetzten zuweisen")}
              </div>
              <select
                value={value}
                onChange={(e) => onChange(e.target.value)}
                className="mt-1 w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50"
              >
                <option value="auto">
                  {t("Auto (department lead)", "Automatisch (Abteilungsleiter)")}
                </option>
                <option value="human">{t("Human reviewer", "Menschlicher Reviewer")}</option>
                {candidates.length > 0 && (
                  <optgroup label={t("Agents", "Agenten")}>
                    {candidates.map((c) => (
                      <option key={c.id} value={`agent:${c.id}`}>
                        {c.name} — {c.role}
                        {c.isLead ? " · lead" : ""}
                      </option>
                    ))}
                  </optgroup>
                )}
              </select>
            </div>
            <div>
              <div className="text-[10px] uppercase tracking-widest text-muted-foreground">
                {t(
                  "Oversight rules — reasoning & behavior",
                  "Überwachungs-Regeln — Denken & Verhalten",
                )}
              </div>
              <div className="mt-1 space-y-1.5 rounded-md border border-border bg-background/30 p-2">
                <InterventionRow
                  label={t("Observe reasoning traces", "Denkspuren beobachten")}
                  on={interventions.watchReasoning}
                  onChange={(v) => setInterventions((s) => ({ ...s, watchReasoning: v }))}
                />
                <InterventionRow
                  label={t(
                    "Drift guard — pause on off-role actions",
                    "Drift-Schutz — pausieren bei rollenfremden Aktionen",
                  )}
                  on={interventions.driftGuard}
                  onChange={(v) => {
                    setInterventions((s) => ({ ...s, driftGuard: v }));
                    persist(value, v);
                  }}
                />
                <InterventionRow
                  label={t(
                    "Daily role audit — compare actions vs. role scope",
                    "Tägliches Rollen-Audit — Aktionen vs. Rollenumfang",
                  )}
                  on={interventions.roleAudit}
                  onChange={(v) => setInterventions((s) => ({ ...s, roleAudit: v }))}
                />
                <InterventionRow
                  label={t("Weekly oversight report", "Wöchentlicher Aufsichtsbericht")}
                  on={interventions.weeklyReport}
                  onChange={(v) => setInterventions((s) => ({ ...s, weeklyReport: v }))}
                />
              </div>
            </div>
          </div>

          <div className="mt-3 flex items-start gap-2 text-[11px] text-muted-foreground">
            <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0 text-primary" />
            <span>
              {t(
                "Prevents agent-driven drift: the supervisor watches reasoning and behavior. Approvals stay off-agent with a human-in-the-loop.",
                "Verhindert Agent-Drift: Der Teamleiter beobachtet Denken und Verhalten. Approvals bleiben off-agent per Human-in-the-Loop.",
              )}
            </span>
          </div>
        </div>
      </div>
    </Panel>
  );
}

function resolveSupervisor(value: string, candidates: Agent[]): Supervisor {
  if (value.startsWith("agent:")) {
    const id = value.slice("agent:".length);
    const a = candidates.find((c) => c.id === id);
    if (a) return { kind: "agent", agent: a, source: "explicit" };
  }
  // "auto" resolves to the department lead among the real candidates, if any.
  if (value === "auto") {
    const lead = candidates.find((c) => c.isLead);
    if (lead) return { kind: "agent", agent: lead, source: "department-lead" };
  }
  return { kind: "human", source: value === "human" ? "explicit" : "fallback" };
}

function SupervisorChip({ supervisor }: { supervisor: Supervisor }) {
  if (supervisor.kind === "human") {
    return (
      <div className="inline-flex items-center gap-2 rounded-md border border-primary/40 bg-primary/10 px-2 py-1.5 text-xs">
        <div className="grid h-5 w-5 place-items-center rounded-full bg-primary/20 text-primary">
          <UserCheck className="h-3 w-3" />
        </div>
        <span className="font-medium text-foreground">Human reviewer</span>
        <span className="rounded-full border border-primary/40 bg-primary/10 px-1.5 py-0.5 text-[9px] uppercase tracking-widest text-primary">
          thinking review
        </span>
      </div>
    );
  }
  const a = supervisor.agent;
  return (
    <div className="inline-flex items-center gap-2 rounded-md border border-primary/40 bg-primary/[0.06] px-2 py-1.5 text-xs">
      <AgentAvatar seed={a.id} size={20} title={a.name} />
      <span className="font-medium text-foreground">{a.name}</span>
      <span className="text-muted-foreground">· {a.role}</span>
      {a.isLead && (
        <span className="rounded-full border border-primary/40 bg-primary/10 px-1.5 py-0.5 text-[9px] uppercase tracking-widest text-primary">
          lead
        </span>
      )}
    </div>
  );
}

function InterventionRow({
  label,
  on,
  onChange,
}: {
  label: string;
  on: boolean;
  onChange: (v: boolean) => void;
}) {
  return (
    <label className="flex cursor-pointer items-center justify-between gap-3 rounded-md px-2 py-1 text-xs text-foreground/90 hover:bg-background/40">
      <span>{label}</span>
      <Toggle on={on} onChange={onChange} />
    </label>
  );
}

function ConfigSectionHeader({
  hint,
  title,
  applies,
}: {
  hint: string;
  title: string;
  /** When a change here takes effect (agent control design §4). */
  applies?: ApplyWhen;
}) {
  return (
    <div>
      <div className="text-[10px] uppercase tracking-widest text-muted-foreground">{hint}</div>
      <h3 className="mt-0.5 font-serif text-lg">{title}</h3>
      {applies && <ApplyBadge when={applies} className="mt-1" />}
    </div>
  );
}

// ---------- Schedule / trigger ----------

/** Which trigger TYPE this agent uses. The standard kinds come first: a cron
 * schedule (ScheduleEditor, unchanged below) and a generic webhook
 * (WebhookTriggerPanel). Under them, as a group of their own, the triggers the
 * organisation's capas bring ("From your apps"): one entry per polled event an
 * enabled capa declares, named by its capa and the event
 * (PolledEventTriggerPanel, e.g. "Email: On new email"). An entry whose capa's
 * tools this agent has no fixed login for is shown muted with a hint that
 * names the app to connect; opening it says how. An agent has at most one
 * schedule and one webhook, and may have several triggers on a capa's event
 * (and on several capas' events at once). */
export function TriggerEditor({
  initial,
  agentName,
  agentId,
  mayManage = true,
  linkedTrigger,
}: {
  initial: string;
  agentName: string;
  agentId: string;
  mayManage?: boolean;
  /** A webhook a link leads to: the editor opens there, whatever else is on. */
  linkedTrigger?: string;
}) {
  const t = useT();
  const { lang } = useLang();
  const { data: triggers } = useAgentTriggers(agentId);
  const { data: events } = useTriggerEvents();
  const { data: access } = useAgentToolAccess(agentId);
  const polledEvents = (events ?? []).filter((event) => event.polled && event.toolKey);
  const { sign: scheduleWork } = useScheduleWork(agentId, agentName);
  // One is made here; Oscar or the API may have added more.
  const webhookTriggers = (triggers ?? []).filter((tr) => tr.kind === "webhook");
  const linked = webhookTriggers.find((tr) => tr.id === linkedTrigger)?.id;
  const eventTab = (source: string | null, type: string | null) => `event:${source}:${type}`;
  const triggersOf = (event: { source: string; type: string }) =>
    (triggers ?? []).filter(
      (tr) => tr.kind === "event" && tr.eventSource === event.source && tr.eventType === event.type,
    );
  const polledTrigger = triggers?.find(
    (tr) =>
      tr.kind === "event" &&
      polledEvents.some((event) => event.source === tr.eventSource && event.type === tr.eventType),
  );
  const cronTrigger = triggers?.find((tr) => tr.kind === "cron");
  const cronOn = !!cronTrigger?.enabled;
  const webhookOn = webhookTriggers.some((tr) => tr.enabled);
  // Opens on the first kind that is on, so an enabled schedule is never hidden
  // behind the webhook tab; picked again once, when the triggers have loaded.
  const firstTab = () =>
    linked || (!cronOn && (webhookOn || (!cronTrigger && webhookTriggers.length > 0)))
      ? "webhook"
      : "cron";
  const [tab, setTab] = useState<string>(firstTab);
  const opened = useRef(triggers !== undefined);
  useEffect(() => {
    if (opened.current || triggers === undefined) return;
    opened.current = true;
    setTab(firstTab());
  }, [triggers]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (polledTrigger && !linked)
      setTab(eventTab(polledTrigger.eventSource, polledTrigger.eventType));
  }, [polledTrigger?.id]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (linked) setTab("webhook");
  }, [linked]);

  const tabClass = (active: boolean, muted = false) =>
    cn(
      "rounded-full border px-2.5 py-1 text-[11px] transition",
      active
        ? "border-primary/60 bg-primary/15 text-primary"
        : "border-border bg-background/40 text-muted-foreground hover:text-foreground",
      muted && !active && "border-dashed opacity-60",
    );
  const openEvent = polledEvents.find((event) => eventTab(event.source, event.type) === tab);
  const tabLabels = polledEventTabLabels(polledEvents, t, lang);
  const connected = (toolKey: string | null) =>
    !!access?.some(
      (row) =>
        row.toolKey === toolKey &&
        row.mode === "fixed" &&
        (!!row.credentialId || !!row.oauthConnectionId),
    );

  const activeLine =
    cronOn && webhookOn
      ? t("Active: schedule + webhook", "Aktiv: Zeitplan + Webhook")
      : cronOn
        ? t("Active: schedule", "Aktiv: Zeitplan")
        : webhookOn
          ? t("Active: webhook", "Aktiv: Webhook")
          : t("No automatic start", "Kein automatischer Start");
  const dot = (
    <span
      data-testid="tab-dot"
      aria-hidden
      className="ml-1.5 inline-block h-1.5 w-1.5 rounded-full bg-primary align-middle"
    />
  );

  return (
    <div className="space-y-3">
      <div className="text-xs text-muted-foreground">{activeLine}</div>
      {scheduleWork && (
        <p role="status" className="flex items-center gap-1.5 text-xs">
          <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
          {scheduleWork}
        </p>
      )}
      <div className="flex flex-wrap gap-1.5">
        <button
          type="button"
          onClick={() => setTab("cron")}
          aria-pressed={tab === "cron"}
          className={tabClass(tab === "cron")}
        >
          <Clock className="mr-1 inline h-3 w-3" />
          {t("Schedule", "Zeitplan")}
          {cronOn && dot}
        </button>
        <button
          type="button"
          onClick={() => setTab("webhook")}
          aria-pressed={tab === "webhook"}
          className={tabClass(tab === "webhook")}
        >
          <Webhook className="mr-1 inline h-3 w-3" />
          {t("Webhook", "Webhook")}
          {webhookOn && dot}
        </button>
      </div>
      {polledEvents.length > 0 && (
        <div role="group" aria-label={t("From your apps", "Aus deinen Apps")}>
          <div className="mb-1.5 text-[10px] uppercase tracking-widest text-muted-foreground">
            {t("From your apps", "Aus deinen Apps")}
          </div>
          <div className="flex flex-wrap gap-1.5">
            {polledEvents.map((event, i) => {
              const id = eventTab(event.source, event.type);
              const app = eventSourceName(event, lang);
              const ready = connected(event.toolKey);
              const count = triggersOf(event).length;
              // "Email: On new email"; a label that already names its app stays.
              const name = tabLabels[i].toLowerCase().includes(app.toLowerCase())
                ? tabLabels[i]
                : `${app}: ${tabLabels[i]}`;
              return (
                <button
                  key={id}
                  type="button"
                  onClick={() => setTab(id)}
                  aria-pressed={tab === id}
                  aria-label={name}
                  title={
                    ready
                      ? undefined
                      : t(
                          "Connect {app} for this agent to use this trigger",
                          "Verbinde {app} für diesen Agenten, um diesen Auslöser zu nutzen",
                        ).replace("{app}", app)
                  }
                  className={tabClass(tab === id, !ready)}
                >
                  <Inbox className="mr-1 inline h-3 w-3" />
                  {name}
                  {count > 0 && <span className="ml-1 opacity-70">({count})</span>}
                  {!ready && (
                    <span className="ml-1 opacity-70">
                      · {t("not connected", "nicht verbunden")}
                    </span>
                  )}
                </button>
              );
            })}
          </div>
        </div>
      )}
      {openEvent ? (
        <PolledEventTriggerPanel
          key={tab}
          agentId={agentId}
          agentName={agentName}
          event={openEvent}
          triggers={triggersOf(openEvent)}
        />
      ) : tab === "webhook" ? (
        webhookTriggers.length > 1 ? (
          <div className="space-y-4">
            {webhookLabels(webhookTriggers).map(({ webhook, label }) => (
              <LinkedWebhook key={webhook.id} label={label} titled linked={webhook.id === linked}>
                <WebhookTriggerPanel
                  agentId={agentId}
                  agentName={agentName}
                  trigger={webhook}
                  mayManage={mayManage}
                />
              </LinkedWebhook>
            ))}
          </div>
        ) : (
          <LinkedWebhook
            label={webhookTriggers[0]?.name?.trim() || "Webhook"}
            titled={!!webhookTriggers[0]?.name?.trim()}
            linked={linked !== undefined}
          >
            <WebhookTriggerPanel
              agentId={agentId}
              agentName={agentName}
              trigger={webhookTriggers[0]}
              mayManage={mayManage}
            />
          </LinkedWebhook>
        )
      ) : (
        <ScheduleEditor
          initial={initial}
          agentName={agentName}
          agentId={agentId}
          mayManage={mayManage}
        />
      )}
    </div>
  );
}

/** One webhook, scrolled to when a link led to it. */
function LinkedWebhook({
  label,
  titled,
  linked,
  children,
}: {
  label: string;
  /** Whether the label is shown too, not only read out. */
  titled: boolean;
  linked: boolean;
  children: ReactNode;
}) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (linked) box.current?.scrollIntoView?.({ block: "center" });
  }, [linked]);
  return (
    <div
      ref={box}
      role="group"
      aria-label={label}
      className={cn(linked && "rounded-md ring-2 ring-primary/40 ring-offset-8 ring-offset-panel")}
    >
      {titled && <div className="mb-1.5 text-xs font-medium">{label}</div>}
      {children}
    </div>
  );
}

/** Generic, n8n-Webhook-node-style trigger: one unguessable URL, any caller,
 * any JSON payload -- no per-source setup (see backend/src/oc8/api/v1/
 * webhooks.py). The URL is not one-time-reveal; it is fetched fresh every
 * time this agent's triggers list loads, so an operator can always come
 * back and re-copy it into the external system's config. */
function WebhookTriggerPanel({
  agentId,
  agentName,
  trigger,
  mayManage = true,
}: {
  agentId: string;
  agentName: string;
  trigger: TriggerDTO | undefined;
  mayManage?: boolean;
}) {
  const t = useT();
  const { data: triggers } = useAgentTriggers(agentId);
  const createTrigger = useCreateAgentTrigger();
  const updateTrigger = useUpdateAgentTrigger();
  const deleteTrigger = useDeleteAgentTrigger();
  // Shared with the schedule: one change at a time, and it goes on to its end
  // when the tab is left.
  const { run, change, sign } = useScheduleWork(agentId, agentName);
  const locked = !mayManage || sign !== undefined;
  const [copied, setCopied] = useState(false);
  const [ask, setAsk] = useState<"create" | "enable" | null>(null);
  const cron = triggers?.find((tr) => tr.kind === "cron");

  // A schedule that is on keeps firing unseen next to a new webhook: ask first.
  function requestCreate() {
    if (locked) return;
    if (cron?.enabled) setAsk("create");
    else start("create", false);
  }

  function switchMessages(carriesMessages: boolean) {
    if (!trigger || locked) return;
    change(
      t("Saving the webhook…", "Webhook wird gespeichert …"),
      () => updateTrigger.mutateAsync({ agentId, triggerId: trigger.id, carriesMessages }),
      t("Couldn't save the change", "Änderung konnte nicht gespeichert werden"),
    );
  }

  // Switching the webhook on next to a schedule that is on asks the same question.
  function switchWebhook(enabled: boolean) {
    if (!trigger || locked) return;
    if (enabled && cron?.enabled) setAsk("enable");
    else if (enabled) start("enable", false);
    else
      change(
        t("Switching the webhook off…", "Webhook wird abgeschaltet …"),
        () => updateTrigger.mutateAsync({ agentId, triggerId: trigger.id, enabled: false }),
        t("Couldn't switch the webhook off", "Webhook konnte nicht abgeschaltet werden"),
      );
  }

  function answer(disableSchedule: boolean) {
    const what = ask;
    setAsk(null);
    if (mayManage && what) start(what, disableSchedule);
  }

  /** Creates the webhook or switches it on; before that switches the schedule
   *  off, if asked to. Nothing starts while the schedule stayed on. */
  function start(what: "create" | "enable", disableSchedule: boolean) {
    const schedule = disableSchedule ? cron : undefined;
    const doing = schedule
      ? t(
          "Switching the schedule off, then the webhook starts…",
          "Zeitplan wird abgeschaltet, danach startet der Webhook …",
        )
      : what === "create"
        ? t("Creating the webhook…", "Webhook wird erstellt …")
        : t("Switching the webhook on…", "Webhook wird eingeschaltet …");
    run(doing, what === "create" ? "webhook" : undefined, async ({ answered, failed }) => {
      if (schedule) {
        try {
          await answered(
            updateTrigger.mutateAsync({ agentId, triggerId: schedule.id, enabled: false }),
          );
        } catch (error) {
          return failed(
            t("Couldn't switch the schedule off", "Zeitplan konnte nicht abgeschaltet werden"),
            reasonOf(error),
          );
        }
      }
      try {
        if (what === "create") {
          await answered(
            createTrigger.mutateAsync({
              agentId,
              kind: "webhook",
              taskText: t(
                `React to whatever this webhook sends, on ${agentName}'s behalf.`,
                `Reagiere auf das, was dieser Webhook sendet, im Namen von ${agentName}.`,
              ),
            }),
          );
        } else if (trigger) {
          await answered(
            updateTrigger.mutateAsync({ agentId, triggerId: trigger.id, enabled: true }),
          );
        }
      } catch (error) {
        const reason = reasonOf(error);
        return failed(
          what === "create"
            ? t("Couldn't create webhook", "Webhook konnte nicht erstellt werden")
            : t("Couldn't switch the webhook on", "Webhook konnte nicht eingeschaltet werden"),
          schedule
            ? fill(
                t(
                  "The schedule is switched off now. Reason: {reason}",
                  "Der Zeitplan ist jetzt abgeschaltet. Grund: {reason}",
                ),
                { reason },
              )
            : reason,
        );
      }
      if (what === "create") {
        toast.success(t("Webhook created", "Webhook erstellt"), { description: agentName });
      }
    });
  }

  const askDialog = (
    <TriggerAlsoRunsDialog
      open={ask !== null}
      message={t(
        "This agent also runs on a schedule ({schedule}). Keep the schedule or switch it off?",
        "Dieser Agent läuft auch nach Zeitplan ({schedule}). Zeitplan behalten oder abschalten?",
      ).replace("{schedule}", cronWords(cron?.cronExpression ?? "", t))}
      disableLabel={t("Switch schedule off", "Zeitplan abschalten")}
      onDisable={() => answer(true)}
      onKeep={() => answer(false)}
      onDismiss={() => setAsk(null)}
    />
  );

  function remove() {
    if (!trigger || locked) return;
    change(
      t("Removing the webhook…", "Webhook wird entfernt …"),
      () => deleteTrigger.mutateAsync({ agentId, triggerId: trigger.id }),
      t("Couldn't remove webhook", "Webhook konnte nicht entfernt werden"),
      () => toast.success(t("Webhook removed", "Webhook entfernt"), { description: agentName }),
    );
  }

  async function copy() {
    if (!trigger?.webhookUrl) return;
    await navigator.clipboard.writeText(trigger.webhookUrl);
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  }

  if (!trigger) {
    return (
      <div className="space-y-3">
        <p className="text-[11px] text-muted-foreground">
          {t(
            "Any system that can send a JSON POST can trigger this agent — no signature or per-source setup needed. The URL itself is the secret, so it isn't shown to anyone who isn't looking at this page.",
            "Jedes System, das per POST JSON senden kann, kann diesen Agenten auslösen — keine Signatur oder Quellen-spezifische Einrichtung nötig. Die URL selbst ist das Geheimnis und wird nur hier angezeigt.",
          )}
        </p>
        <button
          type="button"
          onClick={requestCreate}
          disabled={locked}
          className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition hover:brightness-110 disabled:cursor-not-allowed disabled:opacity-50"
        >
          <Webhook className="h-3.5 w-3.5" />
          {t("Create webhook URL", "Webhook-URL erstellen")}
        </button>
        {askDialog}
      </div>
    );
  }

  return (
    <div className="space-y-2">
      <div className="flex items-center gap-2 rounded-md border border-border bg-background/30 px-3 py-2">
        <code className="min-w-0 flex-1 truncate font-mono text-xs">{trigger.webhookUrl}</code>
        <button
          type="button"
          onClick={copy}
          className="inline-flex shrink-0 items-center gap-1 rounded-md border border-border px-2 py-1 text-[11px] text-muted-foreground transition hover:text-foreground"
        >
          {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}
          {copied ? t("Copied", "Kopiert") : t("Copy", "Kopieren")}
        </button>
      </div>
      <p className="text-[11px] text-muted-foreground">
        {t(
          "Paste this into the external system's webhook / automation config — e.g. Odoo's Automation Rules → Send Webhook Notification.",
          "Trage diese URL in die Webhook-/Automatisierungs-Konfiguration des externen Systems ein — z. B. Odoos Automation Rules → Send Webhook Notification.",
        )}
      </p>
      <div className="flex flex-wrap items-center gap-3">
        <label className="inline-flex items-center gap-2 text-[11px] text-muted-foreground">
          <Switch
            checked={trigger.enabled}
            disabled={locked}
            aria-label={t("Webhook active", "Webhook aktiv")}
            onCheckedChange={switchWebhook}
          />
          {trigger.enabled
            ? t("Webhook is on", "Webhook ist an")
            : t("Webhook is off", "Webhook ist aus")}
        </label>
        <button
          type="button"
          onClick={remove}
          disabled={locked}
          className="inline-flex items-center gap-1 text-[11px] text-muted-foreground transition hover:text-foreground disabled:opacity-50"
        >
          <Trash2 className="h-3 w-3" />
          {t("Remove webhook", "Webhook entfernen")}
        </button>
      </div>
      <WebhookMessagesSwitch
        checked={!!trigger.carriesMessages}
        trigger={trigger}
        disabled={locked}
        onChange={switchMessages}
      />
      {askDialog}
      <TriggerOwner agentId={agentId} trigger={trigger} />
    </div>
  );
}

// ---------- Files ----------
//
// Every file any of this agent's runs has produced (write_output_file, or a
// synced /workspace/output/ mount -- see runtime/workspace.py), across every
// runtime. GET /agents/{id}/workspace/files lists them; content is fetched
// via the shared GET /files/{id} route (downloadFileAttachment), the same
// route chat/instruction attachments use.

function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

// Text-ish content types get an inline preview; everything else (pdf, docx,
// xlsx, images) only offers Download.
const _PREVIEWABLE_CONTENT_TYPES = new Set([
  "text/plain",
  "text/markdown",
  "text/csv",
  "text/html",
]);

// Capped client-side so one huge text file can't pin the tab's memory --
// mirrors the spirit of the old server-side _MAX_WORKSPACE_FILE_BYTES.
const _MAX_PREVIEW_BYTES = 2_000_000;

function WorkspaceFilesPanel({ agentId }: { agentId: string }) {
  const t = useT();
  const files = useAgentWorkspaceFiles(agentId);
  const [selected, setSelected] = useState<WorkspaceFileDTO | null>(null);
  const [preview, setPreview] = useState<{ id: string; text: string; truncated: boolean } | null>(
    null,
  );
  const [previewLoading, setPreviewLoading] = useState(false);
  const [downloadingId, setDownloadingId] = useState<string | null>(null);

  async function handleSelect(f: WorkspaceFileDTO) {
    setSelected(f);
    setPreview(null);
    if (!_PREVIEWABLE_CONTENT_TYPES.has(f.contentType)) return;
    setPreviewLoading(true);
    try {
      const blob = await downloadFileAttachment(f.id);
      const full = await blob.text();
      setPreview({
        id: f.id,
        text: full.slice(0, _MAX_PREVIEW_BYTES),
        truncated: full.length > _MAX_PREVIEW_BYTES,
      });
    } catch {
      toast.error(t("Could not load file preview.", "Dateivorschau konnte nicht geladen werden."));
    } finally {
      setPreviewLoading(false);
    }
  }

  async function handleDownload(f: WorkspaceFileDTO) {
    setDownloadingId(f.id);
    try {
      const blob = await downloadFileAttachment(f.id);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = f.filename;
      a.click();
      URL.revokeObjectURL(url);
    } catch {
      toast.error(t("Download failed.", "Download fehlgeschlagen."));
    } finally {
      setDownloadingId(null);
    }
  }

  if (files.isPending) {
    return (
      <Panel className="p-10 text-center">
        <p className="text-sm text-muted-foreground">
          {t("Loading files…", "Dateien werden geladen…")}
        </p>
      </Panel>
    );
  }

  const data = files.data;
  if (!data || data.files.length === 0) {
    return (
      <Panel className="p-10 text-center">
        <FileText className="mx-auto mb-3 h-6 w-6 text-muted-foreground/60" />
        <p className="text-sm text-muted-foreground">
          {t(
            "This agent has not produced any files yet.",
            "Dieser Agent hat noch keine Dateien erzeugt.",
          )}
        </p>
      </Panel>
    );
  }

  return (
    <div className="grid gap-4 md:grid-cols-[minmax(0,260px)_minmax(0,1fr)]">
      <Panel className="max-h-[480px] overflow-auto p-2">
        <ul className="space-y-0.5">
          {data.files.map((f) => (
            <li key={f.id}>
              <button
                type="button"
                onClick={() => handleSelect(f)}
                className={cn(
                  "flex w-full items-center justify-between gap-2 rounded-md px-2 py-1.5 text-left text-xs transition hover:bg-muted/60",
                  selected?.id === f.id && "bg-muted text-foreground",
                )}
                title={f.filename}
              >
                <span className="truncate font-mono">{f.filename}</span>
                <span className="shrink-0 text-[10px] text-muted-foreground">
                  {formatFileSize(f.sizeBytes)}
                </span>
              </button>
            </li>
          ))}
        </ul>
      </Panel>
      <Panel className="max-h-[480px] overflow-auto p-3">
        {!selected ? (
          <div className="py-10 text-center text-xs text-muted-foreground">
            {t("Select a file to view its contents.", "Datei auswählen, um den Inhalt zu sehen.")}
          </div>
        ) : (
          <>
            <div className="mb-3 flex items-center justify-between gap-2">
              <span className="truncate font-mono text-xs" title={selected.filename}>
                {selected.filename}
              </span>
              <button
                type="button"
                onClick={() => handleDownload(selected)}
                disabled={downloadingId === selected.id}
                className="flex shrink-0 items-center gap-1 rounded-md border px-2 py-1 text-[11px] hover:bg-muted/60 disabled:opacity-50"
              >
                <Download className="h-3 w-3" />
                {t("Download", "Herunterladen")}
              </button>
            </div>
            {previewLoading ? (
              <div className="py-10 text-center text-xs text-muted-foreground">
                {t("Loading…", "Wird geladen…")}
              </div>
            ) : !_PREVIEWABLE_CONTENT_TYPES.has(selected.contentType) ? (
              <div className="py-10 text-center text-xs text-muted-foreground">
                {t(
                  "No inline preview for this file type -- download it instead.",
                  "Keine Inline-Vorschau für diesen Dateityp — lade die Datei herunter.",
                )}
              </div>
            ) : (
              <>
                {preview?.truncated && (
                  <div className="mb-2 text-[11px] text-[color:var(--status-warning)]">
                    {t("File truncated for display.", "Datei für die Anzeige gekürzt.")}
                  </div>
                )}
                <pre className="whitespace-pre-wrap break-words font-mono text-[12px] leading-relaxed">
                  {preview?.text ?? ""}
                </pre>
              </>
            )}
          </>
        )}
      </Panel>
    </div>
  );
}

// ---------- Live Log ----------
//
// Real live run transcript: the current run (useRun, live-patched by the
// "run.status" WS event in src/lib/live/apply-event.ts) plus this agent's
// slice of the activity feed (useActivity, live-patched by "activity.logged").
// No client-side simulation — every line here comes from the backend.

// Ticks every second, but only while `active` -- a terminal run has no
// reason to keep re-rendering its parent once a second forever.
function useNow(active: boolean, intervalMs = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    const id = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(id);
  }, [active, intervalMs]);
  return now;
}

// Matches backend/src/oc8/runtime/reconcile.py's ABANDONED_AFTER (10 min) and
// worker.py's LEASE_LOST_AFTER_MS -- the same window the reconciler and the
// queue's lease reclaim both use. Below this, a quiet run is unremarkable
// (steps legitimately take a while); above it, the reconciler has already
// closed it and this run is no longer live anyway.
const ABANDON_AFTER_MS = 10 * 60 * 1000;
// Threshold before we say anything at all -- steps routinely run past a
// minute on their own, so flagging every gap between heartbeats would just
// be noise. See the design discussion: chosen as a middle ground between
// reacting on the first missed heartbeat (30s) and waiting for half the
// abandon window.
const STALE_AFTER_MS = 2 * 60 * 1000;

export function StalenessNotice({ updatedAt }: { updatedAt: string }) {
  const t = useT();
  const now = useNow(true);
  const staleMs = now - new Date(updatedAt).getTime();
  if (staleMs < STALE_AFTER_MS) return null;
  const remainingMs = Math.max(0, ABANDON_AFTER_MS - staleMs);
  const staleMin = Math.floor(staleMs / 60_000);
  const staleSec = Math.floor((staleMs % 60_000) / 1000);
  const remainingMin = Math.max(1, Math.round(remainingMs / 60_000));
  return (
    <div className="flex items-center gap-1.5 text-xs text-[color:var(--status-warning)]">
      <Clock className="h-3.5 w-3.5" />
      {remainingMs > 0
        ? t(
            `No response for ${staleMin}m ${staleSec}s — oc8 will automatically retry this run in about ${remainingMin} min if it doesn't recover.`,
            `Seit ${staleMin} Min ${staleSec} Sek keine Rückmeldung — oc8 versucht in ca. ${remainingMin} Min automatisch einen Neustart, falls sich das nicht von selbst löst.`,
          )
        : t(
            `No response for ${staleMin}m ${staleSec}s — oc8 should be repairing this run now.`,
            `Seit ${staleMin} Min ${staleSec} Sek keine Rückmeldung — oc8 sollte diesen Lauf jetzt reparieren.`,
          )}
    </div>
  );
}

/** The version a run executed under. Exported for its own test, like
 *  `OverviewTab` and `AgentSkillsTab` already are in this file.
 *
 *  A number and nothing else. Resolving the version's payload here would mean a
 *  second request per run to render four characters, and the operator who wants
 *  the configuration is one click away from it in the Versions tab. */
export function RunPinnedVersion({
  versionNo,
  onOpenVersions,
}: {
  versionNo: number | null | undefined;
  onOpenVersions: () => void;
}) {
  const t = useT();
  // Null for a run created before pinning existed (migration 0099 deliberately
  // did not backfill those). Rendering "v?" would send somebody looking for a
  // version that was never recorded.
  if (versionNo === null || versionNo === undefined) return null;
  return (
    <button
      type="button"
      onClick={onOpenVersions}
      title={t(
        "The configuration version this run is pinned to",
        "Die Konfigurationsversion, auf die dieser Lauf festgelegt ist",
      )}
      className="inline-flex items-center gap-1 rounded-full border border-border px-2 py-0.5 font-mono text-[10px] text-muted-foreground transition hover:text-foreground"
    >
      {`v${versionNo}`}
    </button>
  );
}

// Exported for its own test, like RunPinnedVersion above.
/** The pill in the agent header. While a run of this agent is active it shows
 *  that run's live state (the same pill the Live Log uses); otherwise it falls
 *  back to the agent's own status. */
export function HeaderStatusPill({
  agentId,
  status,
  runId,
  metadataOnly = false,
  runState = null,
}: {
  agentId: string;
  status: import("@/lib/mock-data").AgentStatus;
  runId: string | null;
  /** A personal agent read by anybody but its owner: `runId` is the agent's
   *  current run and `runState` its state from the detail; no run is asked for. */
  metadataOnly?: boolean;
  runState?: string | null;
}) {
  const active = useAgentActiveRunState(
    agentId,
    runId,
    metadataOnly ? { knownState: runState } : undefined,
  );
  return active ? <RunStateBadge state={active} /> : <StatusPill status={status} />;
}

export function LiveLog({
  agentId,
  runId,
  onOpenVersions,
  onBack,
}: {
  agentId: string;
  runId: string | null;
  onOpenVersions: () => void;
  /** Back to the Live tab, whose technical view this is. */
  onBack?: () => void;
}) {
  const t = useT();
  const run = useRun(runId);
  // Asked of the server for THIS agent, and raised by "show more": filtering a
  // global page client-side meant a quiet agent showed an empty feed while its
  // own history sat just past the cut.
  const [feedLimit, setFeedLimit] = useState(50);
  const activity = useActivity({ agentId, limit: feedLimit });
  const agentActivity = activity.data ?? [];
  const mayHaveMore = agentActivity.length >= feedLimit;
  const live = !!runId && !!run.data && !isTerminalRunState(run.data.state);
  const stopVia = run.data?.stopVia ?? null;
  const cancelRun = useCancelRun(runId ?? "", stopVia);
  // Cancel is cooperative (§7.2): a successful call doesn't flip `run.state`
  // itself, it only records intent -- the run stops at its next step
  // boundary and `state` eventually reads "interrupted" on its own. So the
  // answer's `stopping` is kept, keyed to THIS run: the button gives way to
  // "Wird gestoppt …" at once instead of inviting a second click, and to a
  // forced stop once the run is still going a while later.
  const stopping = useStopping(live ? runId : null, run.data?.stopRequestedAt);

  // Ticks the dot's color in step with StalenessNotice's own text below --
  // both read the same threshold, but each keeps its own clock so this
  // component doesn't have to know StalenessNotice renders anything at all.
  const now = useNow(live);
  const stale =
    live && !!run.data && now - new Date(run.data.updatedAt).getTime() >= STALE_AFTER_MS;

  return (
    <div className="space-y-4">
      <Panel className="p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            {onBack && (
              <button
                type="button"
                onClick={onBack}
                className="inline-flex items-center gap-1 rounded-md px-1.5 py-1 text-xs text-muted-foreground transition hover:bg-muted/40 hover:text-foreground"
              >
                <ArrowLeft className="h-3.5 w-3.5" />
                {t("Back to Live", "Zurück zu Live")}
              </button>
            )}
            <span
              className={cn(
                "relative inline-flex h-2.5 w-2.5 rounded-full",
                stale
                  ? "bg-[color:var(--status-warning)]"
                  : live
                    ? "bg-[color:var(--status-running)]"
                    : "bg-muted-foreground/60",
              )}
            >
              {live && !stale && (
                <span className="absolute inset-0 animate-ping rounded-full bg-[color:var(--status-running)] opacity-60" />
              )}
            </span>
            <div className="text-xs uppercase tracking-wider text-muted-foreground">
              {t("Live Log · current run", "Live-Log · aktueller Lauf")}
            </div>
            {stale && run.data && <StalenessNotice updatedAt={run.data.updatedAt} />}
          </div>
          <div className="flex items-center gap-2">
            {live && stopping.stopping && (
              <StoppingNotice
                forceable={stopping.forceable && !!stopVia}
                forcing={cancelRun.isPending}
                onForce={() =>
                  cancelRun.mutate(
                    { force: true },
                    {
                      onError: () =>
                        toast.error(
                          t("Couldn't force the stop", "Stopp konnte nicht erzwungen werden"),
                        ),
                    },
                  )
                }
              />
            )}
            {live && !!stopVia && !stopping.stopping && (
              <button
                type="button"
                onClick={() =>
                  cancelRun.mutate(undefined, {
                    onSuccess: (answer) => {
                      if (runId) stopping.stopped(runId, answer);
                      toast.success(t("Cancel requested", "Abbruch angefordert"), {
                        description: t(
                          "The run will stop at its next step boundary.",
                          "Der Lauf stoppt beim nächsten Schritt.",
                        ),
                      });
                    },
                    onError: () =>
                      toast.error(t("Couldn't cancel run", "Lauf konnte nicht abgebrochen werden")),
                  })
                }
                disabled={cancelRun.isPending}
                title={t("Stop this run", "Diesen Lauf abbrechen")}
                className="inline-flex items-center gap-1.5 rounded-md border border-[color:var(--status-error)]/40 px-2.5 py-1.5 text-xs font-medium text-[color:var(--status-error)] transition hover:bg-[color:var(--status-error)]/10 disabled:cursor-not-allowed disabled:opacity-50"
              >
                <StopCircle className="h-3.5 w-3.5" />
                {t("Stop", "Stoppen")}
              </button>
            )}
            <RunPinnedVersion
              versionNo={run.data?.agentVersionNo}
              onOpenVersions={onOpenVersions}
            />
            {run.data && <RunStateBadge state={run.data.state} />}
          </div>
        </div>
        {runId ? (
          <RunTranscript run={run.data} pending={run.isPending} />
        ) : (
          <div className="py-10 text-center text-xs text-muted-foreground">
            {t(
              "No run in progress. Start one with “Run now”, or wait for the schedule.",
              "Kein Lauf aktiv. Starte einen mit „Jetzt ausführen“ — oder warte auf den Zeitplan.",
            )}
          </div>
        )}
      </Panel>
      <ActivityFeed
        items={agentActivity}
        onShowMore={mayHaveMore ? () => setFeedLimit((n) => n + 50) : undefined}
      />
    </div>
  );
}

function RunTranscript({ run, pending }: { run: RunDTO | undefined; pending: boolean }) {
  const t = useT();
  if (pending) {
    return (
      <div className="py-10 text-center text-xs text-muted-foreground">
        {t("Loading run…", "Lauf wird geladen…")}
      </div>
    );
  }
  if (!run) {
    return (
      <div className="py-10 text-center text-xs text-muted-foreground">
        {t("Run not found.", "Lauf nicht gefunden.")}
      </div>
    );
  }
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <span className="rounded-md border border-border bg-background/40 px-2 py-1 font-mono">
          {t("run", "Lauf")} {run.id.slice(0, 8)}
        </span>
        <RunTokenTotal stepTimings={run.stepTimings} />
        {run.phase && !isStartPhase(run.phase) && (
          <span className="rounded-md border border-border bg-background/40 px-2 py-1">
            {t("phase", "Phase")}: {phaseLabel(run.phase, t)}
          </span>
        )}
      </div>
      <RunStartPhase phase={run.phase} state={run.state} />
      <RunThingNotice thing={run.thing} />
      {run.contentHidden ? (
        <>
          <ContentWithheld />
          {run.state === "waiting_for_input" && <QuestionInMyWork runId={run.id} />}
        </>
      ) : (
        <RunTranscriptContent run={run} />
      )}
    </div>
  );
}

/** A run whose content is withheld asks something this reader answers in My
 *  work: said only while My work offers it to them, by the list and the rule My
 *  work itself uses. */
function QuestionInMyWork({ runId }: { runId: string }) {
  const t = useT();
  const { data: open = [] } = useClarifications();
  const { seats, decidesEverywhere } = useStanding();
  const theirs = open.some(
    (c) => c.runId === runId && mayActOn(seats, decidesEverywhere, c.departmentId),
  );
  if (!theirs) return null;
  return (
    <p className="text-sm">
      {t(
        "A question is open. You answer it in My work.",
        "Eine Frage ist offen. Du beantwortest sie in „Meine Arbeit“.",
      )}
    </p>
  );
}

function RunTranscriptContent({ run }: { run: RunDTO }) {
  const t = useT();
  return (
    <>
      {run.state === "waiting_for_input" &&
        (run.mayAnswer ? <WaitingForInputCallout run={run} /> : <OthersQuestion run={run} />)}
      {run.state === "failed" && <RunFailureReason reason={run.failureReason ?? run.output} />}
      <ConnectionRequiredNotice
        value={run.connectionRequired}
        agentId={run.agentId}
        yours={run.loginIsYours}
      />
      <AccessRefusedNotice run={run} />
      {run.systemChanged && <SystemChangedNotice />}
      <ToolNotices value={run.toolNotices} />
      <ToolDeniedNotice value={run.toolDenied} />
      <RunModelSteps
        stepTimings={run.stepTimings}
        liveReasoning={run.liveReasoning}
        live={!isTerminalRunState(run.state)}
      />
      {run.liveAnswer ? (
        <LiveAnswerPane text={run.liveAnswer} live={!isTerminalRunState(run.state)} />
      ) : (
        // A run opened after it finished (the History tab, a reload) never saw
        // the answer stream in; its stored output is the same text. A failed
        // run's output is its failure reason, already shown above.
        run.output && run.state === "done" && <LiveAnswerPane text={run.output} live={false} />
      )}
      {run.transcript && run.transcript.length > 0 && (
        <LiveTranscriptPane transcript={run.transcript} live={!isTerminalRunState(run.state)} />
      )}
      <RunComponents components={run.components} />
      {run.todos && run.todos.length > 0 && <RunTodoList todos={run.todos} />}
      <div className="max-h-[360px] min-h-[160px] overflow-auto rounded-md border border-border bg-background/60 p-3 font-mono text-[12px] leading-relaxed">
        {run.toolCalls.length === 0 ? (
          <div className="py-6 text-center text-xs text-muted-foreground">
            {t("No tool calls yet.", "Noch keine Tool-Aufrufe.")}
          </div>
        ) : (
          run.toolCalls.map((call, i) => <ToolCallRow key={i} call={call} />)
        )}
      </div>
    </>
  );
}

// Growing pane for the model's own answer as it streams in (Stage 2 token
// streaming), fed by "run.token_delta" events (see apply-event.ts) -- the
// SAME terminal look and same scroll-position rule as LiveTranscriptPane
// below, but rendering one continuous string rather than joining an array
// of separate stdout lines, since token fragments are words of one answer,
// not log lines. Applies to every runtime: unlike run.output_delta (raw
// container stdout, container runtimes only), run.token_delta comes from
// wherever the model call itself runs -- in-process or isolated.
function LiveAnswerPane({ text, live }: { text: string; live: boolean }) {
  const t = useT();
  const scrollRef = useRef<HTMLDivElement>(null);
  const stickToBottomRef = useRef(true);

  useEffect(() => {
    const el = scrollRef.current;
    if (el && stickToBottomRef.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [text]);

  function onScroll() {
    const el = scrollRef.current;
    if (!el) return;
    stickToBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 32;
  }

  return (
    <div>
      <div className="mb-1 flex items-center gap-1.5 text-[11px] uppercase tracking-wider text-muted-foreground">
        {live && (
          <span className="relative inline-flex h-1.5 w-1.5 rounded-full bg-[color:var(--status-running)]">
            <span className="absolute inset-0 animate-ping rounded-full bg-[color:var(--status-running)] opacity-60" />
          </span>
        )}
        {t("Answer", "Antwort")}
      </div>
      <div
        ref={scrollRef}
        onScroll={onScroll}
        className="max-h-[280px] overflow-auto rounded-md border border-border bg-black/90 p-3 font-mono text-[11px] leading-relaxed text-emerald-300"
      >
        <pre className="whitespace-pre-wrap break-words">{text}</pre>
      </div>
    </div>
  );
}

// Growing, terminal-like output pane for a containerized runtime's raw
// stdout, fed by "run.output_delta" events (see apply-event.ts). Auto-scrolls
// to the bottom on every new chunk UNLESS the operator has scrolled up to
// read something earlier -- checked by distance-from-bottom right before the
// chunk that triggered the re-render is appended, so a deliberate scroll-back
// is never yanked back down mid-read.
function LiveTranscriptPane({ transcript, live }: { transcript: string[]; live: boolean }) {
  const t = useT();
  const scrollRef = useRef<HTMLDivElement>(null);
  const stickToBottomRef = useRef(true);

  useEffect(() => {
    const el = scrollRef.current;
    if (el && stickToBottomRef.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [transcript]);

  function onScroll() {
    const el = scrollRef.current;
    if (!el) return;
    stickToBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 32;
  }

  return (
    <div>
      <div className="mb-1 flex items-center gap-1.5 text-[11px] uppercase tracking-wider text-muted-foreground">
        {live && (
          <span className="relative inline-flex h-1.5 w-1.5 rounded-full bg-[color:var(--status-running)]">
            <span className="absolute inset-0 animate-ping rounded-full bg-[color:var(--status-running)] opacity-60" />
          </span>
        )}
        {t("Output", "Ausgabe")}
      </div>
      <div
        ref={scrollRef}
        onScroll={onScroll}
        className="max-h-[280px] overflow-auto rounded-md border border-border bg-black/90 p-3 font-mono text-[11px] leading-relaxed text-emerald-300"
      >
        <pre className="whitespace-pre-wrap break-words">{transcript.join("\n")}</pre>
      </div>
    </div>
  );
}

// Callout for a run suspended in `waiting_for_input` (RunStateBadge already
// renders the amber badge for this state above — this adds the answer
// affordance below it). Shows the real backend `run.question`; older runs
// that predate the field fall back to a generic prompt, but the textarea and
// submit path are identical either way.
function WaitingForInputCallout({ run }: { run: RunDTO }) {
  const t = useT();
  const answerRun = useAnswerRun(run.id);
  const [answer, setAnswer] = useState("");

  function submit() {
    const trimmed = answer.trim();
    if (!trimmed) return;
    answerRun.mutate(trimmed, {
      onSuccess: () => {
        setAnswer("");
        toast.success(t("Answer sent", "Antwort gesendet"));
      },
      onError: () => toast.error(t("Couldn't send answer", "Antwort konnte nicht gesendet werden")),
    });
  }

  return (
    <div className="rounded-md border border-[color:var(--status-warning)]/40 bg-[color:var(--status-warning)]/10 p-3">
      <div className="flex items-start gap-2 text-sm text-foreground/90">
        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-[color:var(--status-warning)]" />
        <p>
          {run.question ??
            t("The agent is waiting for your input.", "Der Agent wartet auf deine Eingabe.")}
        </p>
      </div>
      <textarea
        rows={3}
        value={answer}
        onChange={(e) => setAnswer(e.target.value)}
        placeholder={t("Type your answer…", "Antwort eingeben…")}
        className="mt-3 w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50"
      />
      <div className="mt-2 flex justify-end">
        <button
          type="button"
          onClick={submit}
          disabled={answerRun.isPending || !answer.trim()}
          className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition hover:opacity-90 disabled:opacity-50"
        >
          <MessageSquare className="h-3.5 w-3.5" />
          {answerRun.isPending
            ? t("Sending…", "Wird gesendet…")
            : t("Send answer", "Antwort senden")}
        </button>
      </div>
    </div>
  );
}

/** The question of a run whose answer the server would not take from this
 *  reader here (`mayAnswer`). My work lists what they may answer. */
function OthersQuestion({ run }: { run: RunDTO }) {
  const t = useT();
  return (
    <div className="space-y-1 rounded-md border border-[color:var(--status-warning)]/40 bg-[color:var(--status-warning)]/10 p-3 text-sm">
      {run.question && <p className="text-foreground/90">{run.question}</p>}
      <p className="text-xs text-muted-foreground">
        {t(
          "You can't answer this question here. The questions you may answer are in My work.",
          "Du kannst diese Frage hier nicht beantworten. Fragen, die du beantworten darfst, stehen in „Meine Arbeit“.",
        )}
      </p>
    </div>
  );
}

// toolCalls is `Array<Record<string, unknown>>` with no fixed schema on the
// wire yet — render whichever recognizable keys are present and fall back to
// the raw JSON so nothing silently disappears.
// The agent's most recent todo_write call -- whole-list-replace, so this
// always reflects its current plan, not a history of every edit.
function RunTodoList({ todos }: { todos: RunTodoDTO[] }) {
  const t = useT();
  return (
    <div className="rounded-md border border-border bg-background/40 p-3">
      <div className="mb-2 text-[11px] uppercase tracking-wider text-muted-foreground">
        {t("Todos", "Todos")}
      </div>
      <ul className="space-y-1">
        {todos.map((todo, i) => (
          <li key={i} className="flex items-start gap-2 text-xs">
            {todo.status === "completed" ? (
              <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[color:var(--status-success)]" />
            ) : todo.status === "in_progress" ? (
              <CircleDot className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[color:var(--status-running)]" />
            ) : (
              <Circle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-muted-foreground" />
            )}
            <span
              className={cn(
                "min-w-0",
                todo.status === "completed" && "text-muted-foreground line-through",
              )}
            >
              {todo.content}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** `{ model: "calendar.event", limit: 80 }` on one line, for a row. */
function argumentsInline(args: unknown): string {
  if (!args || typeof args !== "object" || Array.isArray(args)) return "";
  return Object.entries(args as Record<string, unknown>)
    .map(([key, value]) => `${key}: ${JSON.stringify(value)}`)
    .join(", ");
}

function asText(value: unknown): string | undefined {
  if (value === undefined || value === null || value === "") return undefined;
  return typeof value === "string" ? value : JSON.stringify(value);
}

// One call of a run: what it asked for (`arguments`, which both runtimes
// write) and what came back. It read `input`, which no runtime writes, and
// fell back to the whole entry as JSON -- so a person never saw the request.
export function ToolCallRow({ call }: { call: Record<string, unknown> }) {
  const [open, setOpen] = useState(false);
  const name =
    (call.tool as string | undefined) ??
    (call.name as string | undefined) ??
    (call.toolName as string | undefined) ??
    "tool call";
  const status = (call.state as string | undefined) ?? (call.status as string | undefined);
  const args = call.arguments ?? call.input;
  const inline = typeof args === "string" ? args : argumentsInline(args);
  const result = asText(call.result) ?? asText(call.output) ?? asText(call.error);
  return (
    <div className="border-b border-border/50 py-1 last:border-0">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex w-full flex-wrap items-start gap-2 text-left"
      >
        {open ? (
          <ChevronDown className="mt-0.5 h-3 w-3 shrink-0 text-muted-foreground" />
        ) : (
          <ChevronRight className="mt-0.5 h-3 w-3 shrink-0 text-muted-foreground" />
        )}
        <Wrench className="mt-0.5 h-3 w-3 shrink-0 text-primary" />
        <span className="font-medium text-foreground/90">{name}</span>
        {status && (
          <span className="rounded border border-border px-1 text-[10px] uppercase text-muted-foreground">
            {status}
          </span>
        )}
        {inline && <span className="min-w-0 flex-1 truncate text-muted-foreground">{inline}</span>}
      </button>
      {!open && result && <div className="truncate pl-10 text-muted-foreground/80">→ {result}</div>}
      {open && (
        <div className="space-y-1 pl-10 pt-1">
          <pre className="whitespace-pre-wrap break-all text-muted-foreground">
            {typeof args === "string" ? args : JSON.stringify(args ?? {}, null, 2)}
          </pre>
          {result && (
            <pre className="whitespace-pre-wrap break-all text-foreground/80">→ {result}</pre>
          )}
        </div>
      )}
    </div>
  );
}

// What the whole run used, summed over its steps. Each step sends the whole
// conversation again, so input tokens grow with every step -- the number that
// surprises people, said where they see it.
export function RunTokenTotal({
  stepTimings,
}: {
  stepTimings: Array<Record<string, unknown>> | undefined;
}) {
  const t = useT();
  const { lang } = useLang();
  const steps = (stepTimings ?? []).filter(
    (s) => typeof s.tokensIn === "number" || typeof s.tokensOut === "number",
  );
  if (steps.length === 0) return null;
  const sum = (key: "tokensIn" | "tokensOut") =>
    steps.reduce((total, s) => total + (typeof s[key] === "number" ? (s[key] as number) : 0), 0);
  const n = (value: number) => formatTokens(value, lang);
  return (
    <span
      className="rounded-md border border-border bg-background/40 px-2 py-1"
      title={t(
        "Every step sends the whole conversation again -- instructions, skills, the tool list and every earlier result -- so input tokens add up with each step.",
        "Jeder Schritt schickt das ganze Gespräch erneut -- Anweisungen, Skills, die Tool-Liste und alle bisherigen Ergebnisse --, daher summieren sich die Eingabe-Token mit jedem Schritt.",
      )}
    >
      {t(
        `tokens: ${n(sum("tokensIn"))} in · ${n(sum("tokensOut"))} out`,
        `Token: ${n(sum("tokensIn"))} Eingabe · ${n(sum("tokensOut"))} Antwort`,
      )}
    </span>
  );
}

function ActivityFeed({ items, onShowMore }: { items: ActivityItem[]; onShowMore?: () => void }) {
  const t = useT();
  return (
    <Panel className="p-5">
      <div className="mb-3 flex items-center justify-between gap-2">
        <span className="text-xs uppercase tracking-wider text-muted-foreground">
          {t("Activity feed", "Aktivitäts-Feed")}
        </span>
        <span className="font-mono text-[10px] text-muted-foreground">{items.length}</span>
      </div>
      {items.length === 0 ? (
        <div className="py-8 text-center text-xs text-muted-foreground">
          {t("No activity yet for this agent.", "Noch keine Aktivität für diesen Agenten.")}
        </div>
      ) : (
        <>
          <ul className="divide-y divide-border">
            {items.map((it) => (
              <ActivityRow key={it.id} item={it} />
            ))}
          </ul>
          {onShowMore && (
            <button
              type="button"
              onClick={onShowMore}
              className="mt-3 w-full rounded-md border border-border py-2 text-xs text-muted-foreground transition hover:bg-muted/40"
            >
              {t("Show older", "Ältere anzeigen")}
            </button>
          )}
        </>
      )}
    </Panel>
  );
}

function ActivityRow({ item }: { item: ActivityItem }) {
  const t = useT();
  const color =
    item.status === "success"
      ? "var(--status-running)"
      : item.status === "warning"
        ? "var(--status-warning)"
        : item.status === "error"
          ? "var(--status-error)"
          : "var(--primary)";
  return (
    <li className="py-2">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span
          className="rounded-full px-2 py-0.5 text-[10px] font-medium"
          style={{
            color,
            background: `color-mix(in oklab, ${color} 12%, transparent)`,
            border: `1px solid color-mix(in oklab, ${color} 30%, transparent)`,
          }}
        >
          {item.status}
        </span>
        {item.cacheHit && (
          <span
            className="rounded-full border border-border px-2 py-0.5 text-[10px] font-medium text-muted-foreground"
            title={t(
              "Answered from the department cache, not a fresh model call",
              "Aus dem Department-Cache beantwortet, kein frischer Modell-Aufruf",
            )}
          >
            {t("cached", "aus Cache")}
          </span>
        )}
        <span className="min-w-0 flex-1 truncate text-foreground/90">{item.message}</span>
        <span className="font-mono text-xs text-muted-foreground">{item.time}</span>
      </div>
      {item.detail?.startsWith("http://") || item.detail?.startsWith("https://") ? (
        <a
          href={item.detail}
          target="_blank"
          rel="noreferrer"
          className="mt-1 inline-block text-xs text-primary underline"
        >
          {t("Open record", "Datensatz öffnen")}
        </a>
      ) : (
        item.detail && <p className="mt-1 text-xs text-muted-foreground">{item.detail}</p>
      )}
    </li>
  );
}

// ---------- History ----------
//
// Every run of this agent, newest first, a page at a time (GET
// /agents/{id}/runs). A row opens into the SAME transcript the Live Log shows
// for the current run -- RunTranscript, with its per-step "Thought" blocks,
// token budgets, tool calls, answer and failure reason -- fetched through
// useRun, so a run that is still going keeps updating here too.

const HISTORY_PAGE_SIZE = 20;

function useRunSourceLabel(): (source: string) => string {
  const t = useT();
  return (source) =>
    ({
      manual: t("manual", "manuell"),
      cron: t("schedule", "Zeitplan"),
      event: t("event", "Ereignis"),
      webhook: t("webhook", "Webhook"),
      delegation: t("delegation", "Delegation"),
      decision: t("decision", "Entscheidung"),
      handoff: t("handoff", "Übergabe"),
      chat: t("chat", "Chat"),
      batch: t("batch", "Batch"),
    })[source] ?? source;
}

export function AgentRunHistory({
  agentId,
  onOpenVersions,
}: {
  agentId: string;
  onOpenVersions: () => void;
}) {
  const t = useT();
  const [offset, setOffset] = useState(0);
  const [openRunId, setOpenRunId] = useState<string | null>(null);
  const [source, setSource] = useState<"batch" | undefined>(undefined);
  const runs = useAgentRuns(agentId, { limit: HISTORY_PAGE_SIZE, offset, source });
  const items = runs.data?.items ?? [];
  const total = runs.data?.totalCount ?? 0;
  const from = total === 0 ? 0 : offset + 1;
  const to = offset + items.length;

  return (
    <Panel className="p-5">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="text-xs uppercase tracking-wider text-muted-foreground">
          {t("Run history", "Ausführungsverlauf")}
        </div>
        <div className="flex gap-1" role="group" aria-label={t("Show", "Anzeigen")}>
          {(
            [
              [undefined, t("All runs", "Alle Läufe")],
              ["batch", t("Batch", "Batch")],
            ] as const
          ).map(([value, label]) => (
            <button
              key={label}
              type="button"
              aria-pressed={source === value}
              onClick={() => {
                setSource(value);
                setOffset(0);
                setOpenRunId(null);
              }}
              className={cn(
                "rounded-md border px-2 py-0.5 text-xs transition",
                source === value
                  ? "border-primary text-foreground"
                  : "border-border text-muted-foreground hover:text-foreground",
              )}
            >
              {label}
            </button>
          ))}
        </div>
        {total > 0 && (
          <span className="font-mono text-[10px] text-muted-foreground" data-testid="history-range">
            {t(`${from}–${to} of ${total}`, `${from}–${to} von ${total}`)}
          </span>
        )}
      </div>
      {runs.isPending ? (
        <div className="py-10 text-center text-xs text-muted-foreground">
          {t("Loading runs…", "Läufe werden geladen…")}
        </div>
      ) : runs.isError ? (
        <div className="py-10 text-center text-xs text-muted-foreground">
          {t(
            "Couldn't load the run history.",
            "Der Ausführungsverlauf konnte nicht geladen werden.",
          )}
        </div>
      ) : items.length === 0 ? (
        <div className="py-10 text-center">
          <Clock className="mx-auto mb-3 h-6 w-6 text-muted-foreground/60" />
          <p className="text-sm text-muted-foreground">
            {source === "batch"
              ? t("No batch runs yet.", "Noch keine Batch-Läufe.")
              : t(
                  "This agent has not run yet. Its runs will appear here.",
                  "Dieser Agent ist noch nicht gelaufen. Seine Läufe erscheinen hier.",
                )}
          </p>
        </div>
      ) : (
        <ul className="divide-y divide-border rounded-md border border-border">
          {items.map((run) => (
            <RunHistoryRow
              key={run.id}
              run={run}
              open={openRunId === run.id}
              onToggle={() => setOpenRunId((cur) => (cur === run.id ? null : run.id))}
              onOpenVersions={onOpenVersions}
            />
          ))}
        </ul>
      )}
      {total > HISTORY_PAGE_SIZE && (
        <div className="mt-3 flex items-center justify-end gap-2">
          <button
            type="button"
            onClick={() => setOffset((o) => Math.max(0, o - HISTORY_PAGE_SIZE))}
            disabled={offset === 0}
            className="rounded-md border border-border px-3 py-1.5 text-xs text-muted-foreground transition hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
          >
            {t("Newer", "Neuere")}
          </button>
          <button
            type="button"
            onClick={() => setOffset((o) => o + HISTORY_PAGE_SIZE)}
            disabled={to >= total}
            className="rounded-md border border-border px-3 py-1.5 text-xs text-muted-foreground transition hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
          >
            {t("Older", "Ältere")}
          </button>
        </div>
      )}
    </Panel>
  );
}

function RunHistoryRow({
  run,
  open,
  onToggle,
  onOpenVersions,
}: {
  run: RunSummaryDTO;
  open: boolean;
  onToggle: () => void;
  onOpenVersions: () => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const sourceLabel = useRunSourceLabel();
  const started = new Date(run.startedAt ?? run.createdAt).toLocaleString(
    lang === "de" ? "de-DE" : "en-US",
    { dateStyle: "medium", timeStyle: "short" },
  );
  const excerpt = run.taskExcerpt ?? run.outputExcerpt ?? run.failureReason;
  return (
    <li data-testid="run-history-row">
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        className="flex w-full flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2 text-left text-xs transition hover:bg-muted/40"
      >
        {open ? (
          <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
        ) : (
          <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
        )}
        <RunStateBadge state={run.state} />
        <span className="tabular-nums text-foreground/90">{started}</span>
        <span className="tabular-nums text-muted-foreground" title={t("Duration", "Dauer")}>
          {formatMs(run.durationMs)}
        </span>
        <span className="rounded border border-border px-1.5 py-0.5 text-[10px] text-muted-foreground">
          {sourceLabel(run.source)}
        </span>
        {excerpt && (
          <span className="min-w-0 flex-1 basis-48 truncate text-muted-foreground">{excerpt}</span>
        )}
        {run.contentHidden && <ContentWithheld className="min-w-0 flex-1 basis-48 text-xs" />}
      </button>
      {open && (
        <div className="border-t border-border bg-background/30 p-3">
          <RunHistoryDetail runId={run.id} onOpenVersions={onOpenVersions} />
        </div>
      )}
    </li>
  );
}

function RunHistoryDetail({
  runId,
  onOpenVersions,
}: {
  runId: string;
  onOpenVersions: () => void;
}) {
  const run = useRun(runId);
  return (
    <div className="space-y-2">
      {run.data && (
        <div className="flex justify-end">
          <RunPinnedVersion versionNo={run.data.agentVersionNo} onOpenVersions={onOpenVersions} />
        </div>
      )}
      <RunTranscript run={run.data} pending={run.isPending} />
    </div>
  );
}

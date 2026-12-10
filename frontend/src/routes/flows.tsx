import { createFileRoute } from "@tanstack/react-router";
import { useMemo, useState } from "react";
import { toast } from "sonner";
import {
  AlertTriangle,
  Archive,
  ArrowRight,
  Bolt,
  Bot,
  Building2,
  CheckCircle2,
  ChevronRight,
  Clock,
  Plus,
  ShieldCheck,
  Sparkles,
  Play,
  Square,
} from "lucide-react";
import { Panel } from "@/components/app-shell";
import { useConfirm } from "@/hooks/use-confirm";
import { CreateFlowDialog } from "@/components/flows/create-flow-dialog";
import { DEFAULT_REPEAT_MAX, kindLabel } from "@/components/flows/flow-draft";
import { FlowRunStages, RunRounds, RunStatusBadge } from "@/components/flows/flow-run-stages";
import { StartFlowDialog } from "@/components/flows/start-flow-dialog";
import {
  flowToYaml,
  validateFlowContracts,
  type FlowDef,
  type FlowStage,
} from "@/lib/collaboration";
import {
  useAgents,
  useArchiveFlow,
  useCancelFlowRun,
  useDepartments,
  useFlows,
  useFlowRuns,
  type FlowListDTO,
  type FlowRunDTO,
} from "@/lib/hooks";
import { stageStatusColor } from "@/lib/flows";
import { useMay } from "@/lib/governance-hooks";
import { useT } from "@/lib/i18n";
import { urlId } from "@/lib/ids";
import { cn } from "@/lib/utils";

type SpecStage = {
  id: string;
  kind?: FlowStage["kind"];
  handoff?: { type?: string; to_department_id?: string; gate?: string };
  agent?: { agent_id?: string };
  for_each?: { agent_id?: string };
  approval?: { department_id?: string };
  repeat?: { back_to?: string; when?: string; max?: number } | null;
};
type SpecShape = { trigger?: { from_department_id?: string }; stages?: SpecStage[] };

function mapFlow(
  d: FlowListDTO,
  deptName: (id: string) => string,
  agentName: (id: string) => string,
): FlowDef {
  const spec = d.spec as unknown as SpecShape;
  const fromDept = deptName(spec.trigger?.from_department_id ?? "");
  const stages: FlowStage[] = (spec.stages ?? []).map((s) => {
    const kind = s.kind ?? "handoff";
    return {
      id: s.id,
      kind,
      label: s.id,
      handoffType: s.handoff?.type ?? "",
      sourceDept: fromDept,
      // Where the stage's work goes: the receiving department, the agent
      // that runs, or the department that decides.
      targetDept:
        kind === "agent" || kind === "for_each"
          ? agentName((s.agent ?? s.for_each)?.agent_id ?? "")
          : deptName(s.approval?.department_id ?? s.handoff?.to_department_id ?? ""),
      gate: kind === "approval" || s.handoff?.gate === "approval" ? "approval" : "auto",
      timeout: "",
      repeat: s.repeat?.back_to
        ? {
            backTo: s.repeat.back_to,
            when: s.repeat.when ?? "",
            max: s.repeat.max ?? DEFAULT_REPEAT_MAX,
          }
        : undefined,
    };
  });
  const departments = Array.from(
    new Set([
      fromDept,
      ...stages.filter((s) => s.kind !== "agent" && s.kind !== "for_each").map((s) => s.targetDept),
    ]),
  ).filter(Boolean);
  return {
    id: d.id,
    name: d.name,
    version: d.semver,
    status: "active",
    departments,
    runs: d.runCount,
    stages,
    compensations: [],
  };
}

export const Route = createFileRoute("/flows")({
  // `?runId=` opens that run (the `flow.finished` notification links here).
  validateSearch: (search: Record<string, unknown>): { runId?: string } => {
    const runId = urlId(search.runId);
    return runId ? { runId } : {};
  },
  component: FlowsRoute,
});

function FlowsRoute() {
  const { runId } = Route.useSearch();
  return <FlowsPage initialRunId={runId} />;
}

/** A run's display name: the start data's customer, else its short id. */
function runLabel(r: FlowRunDTO): string {
  const customer = (r.context as Record<string, unknown> | undefined)?.customer;
  return customer ? String(customer) : r.id.slice(0, 8);
}

export function FlowsPage({ initialRunId }: { initialRunId?: string } = {}) {
  const { data: flowDtos = [] } = useFlows();
  const { data: runDtos = [] } = useFlowRuns();
  // Picker over the whole tenant, not a paginated list view.
  const { data: departmentsPage } = useDepartments({ pageSize: 200 });
  const departments = departmentsPage?.items ?? [];
  const { data: agentsPage } = useAgents({ pageSize: 200 });
  const [picked, setSelected] = useState<string | null>(null);
  const [view, setView] = useState<"canvas" | "yaml">("canvas");
  const [openRun, setOpenRun] = useState<string | null>(initialRunId ?? null);
  // Until a flow is picked, a run opened from the address bar shows its flow.
  const selected = picked ?? runDtos.find((r) => r.id === openRun)?.flowId ?? null;
  const [createOpen, setCreateOpen] = useState(false);
  const t = useT();
  const may = useMay();
  // Archive, cancel and publish all need flow:manage (cancel too: it rejects
  // handoffs and stops agent runs in every department the flow reaches).
  const mayManageFlows = may("flow:manage");
  // Starting a run takes run:start, as `POST /flow-versions/{id}/start` does.
  const mayStartRuns = may("run:start");
  const [startOpen, setStartOpen] = useState(false);
  const { confirm, ConfirmDialog } = useConfirm();
  const archiveFlow = useArchiveFlow();
  const cancelRun = useCancelFlowRun();

  const deptName = useMemo(() => {
    const map = new Map(departments.map((d) => [d.id, d.name]));
    return (id: string) => map.get(id) ?? id;
  }, [departments]);

  const agentName = useMemo(() => {
    const map = new Map((agentsPage?.items ?? []).map((a) => [a.id, a.name]));
    return (id: string) => map.get(id) ?? id;
  }, [agentsPage]);

  const flowList = useMemo(
    () => flowDtos.map((d) => mapFlow(d, deptName, agentName)),
    [flowDtos, deptName, agentName],
  );

  const flow = flowList.find((f) => f.id === selected) ?? null;
  const flowDto = flowDtos.find((d) => d.id === selected);
  const problems = flow ? validateFlowContracts(flow) : [];
  const runs = flow ? runDtos.filter((r) => r.flowId === flow.id) : [];
  const run = openRun ? (runs.find((r) => r.id === openRun) ?? null) : null;

  async function onArchive(f: FlowDef) {
    const ok = await confirm({
      title: t("Archive flow?", "Flow archivieren?"),
      description: t(
        `Archive "${f.name}"? It disappears from this list and can no longer be started. Its runs that are still going are cancelled too: their open handoffs are rejected. Publishing the flow again brings it back.`,
        `"${f.name}" archivieren? Der Flow verschwindet aus dieser Liste und kann nicht mehr gestartet werden. Seine noch laufenden Runs werden dabei abgebrochen, ihre offenen Übergaben abgelehnt. Wenn du den Flow erneut veröffentlichst, ist er wieder da.`,
      ),
      confirmLabel: t("Archive", "Archivieren"),
      cancelLabel: t("Cancel", "Abbrechen"),
    });
    if (!ok) return;
    archiveFlow.mutate(f.id, {
      onSuccess: () => {
        toast.success(t("Flow archived", "Flow archiviert"), { description: f.name });
        setSelected(null);
        setOpenRun(null);
      },
      onError: (error) =>
        toast.error(t("Could not archive the flow", "Flow konnte nicht archiviert werden"), {
          description: error instanceof Error ? error.message : String(error),
        }),
    });
  }

  async function onCancelRun(r: FlowRunDTO) {
    const ok = await confirm({
      title: t("Cancel flow run?", "Flow-Run abbrechen?"),
      description: t(
        "Its open handoffs are rejected, open approval cards are withdrawn, running agent and for-each stages are stopped and agent runs working on handoffs are asked to stop. A run waiting for an answer or an approval stops once it resumes. Completed stages stay as they are. This cannot be undone.",
        "Seine offenen Übergaben werden abgelehnt, offene Freigabekarten werden zurückgezogen, laufende Agenten- und Für-jeden-Eintrag-Stufen werden gestoppt, und Agenten-Runs, die an Übergaben arbeiten, werden zum Stoppen aufgefordert. Ein Run, der auf eine Antwort oder Freigabe wartet, stoppt, sobald er weiterläuft. Abgeschlossene Stufen bleiben, wie sie sind. Das kann nicht rückgängig gemacht werden.",
      ),
      confirmLabel: t("Cancel run", "Run abbrechen"),
      cancelLabel: t("Keep running", "Weiterlaufen lassen"),
    });
    if (!ok) return;
    cancelRun.mutate(r.id, {
      onSuccess: () => toast.success(t("Flow run cancelled", "Flow-Run abgebrochen")),
      onError: (error) =>
        toast.error(t("Could not cancel the run", "Run konnte nicht abgebrochen werden"), {
          description: error instanceof Error ? error.message : String(error),
        }),
    });
  }

  return (
    <div className="space-y-5">
      {ConfirmDialog}
      {/* Flow list */}
      <section>
        <div className="mb-3 flex items-center justify-between">
          <h3 className="font-serif text-lg">Flows</h3>
          <button
            onClick={() => setCreateOpen(true)}
            className="inline-flex items-center gap-1 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground"
          >
            <Plus className="h-3.5 w-3.5" /> New flow
          </button>
        </div>
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {flowList.map((f) => (
            <button
              key={f.id}
              onClick={() => setSelected(f.id)}
              className={cn(
                "text-left rounded-xl border bg-panel p-4 transition hover:border-primary/50",
                selected === f.id ? "border-primary/60" : "border-border",
              )}
            >
              <div className="flex items-center gap-2">
                <Sparkles className="h-4 w-4 text-primary" />
                <span className="font-serif text-base">{f.name}</span>
                <span className="ml-auto rounded-full border border-border bg-background/40 px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
                  {f.version}
                </span>
              </div>
              <div className="mt-2 flex items-center gap-2 text-[11px]">
                <StatusBadge s={f.status} />
                <span className="text-muted-foreground">· {f.runs} runs</span>
              </div>
              <div className="mt-3 flex flex-wrap gap-1.5">
                {f.departments.map((d) => (
                  <DeptChip key={d} id={d} />
                ))}
              </div>
            </button>
          ))}
          {flowList.length === 0 && (
            <Panel className="col-span-full border-dashed px-5 py-10 text-center">
              <Sparkles className="mx-auto h-5 w-5 text-primary" />
              <p className="mt-3 font-medium">No flows yet</p>
              <p className="mt-1 text-sm text-muted-foreground">
                Create a flow to coordinate a handoff between departments.
              </p>
              <button
                onClick={() => setCreateOpen(true)}
                className="mt-4 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground"
              >
                Create first flow
              </button>
            </Panel>
          )}
        </div>
      </section>

      <CreateFlowDialog
        open={createOpen}
        onOpenChange={setCreateOpen}
        departments={departments}
        onCreated={setSelected}
      />

      {/* Selected flow: canvas / yaml */}
      {flow && (
        <Panel className="overflow-hidden">
          <header className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
            <h4 className="font-serif text-base">{flow.name}</h4>
            <span className="rounded-full border border-border bg-background/40 px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
              {flow.version}
            </span>
            {problems.length > 0 && (
              <span className="inline-flex items-center gap-1 rounded-full border border-[color:var(--status-error)]/40 bg-[color:var(--status-error)]/10 px-2 py-0.5 text-[10px] text-[color:var(--status-error)]">
                <AlertTriangle className="h-3 w-3" /> {problems.length} contract issue
              </span>
            )}
            {mayStartRuns && flowDto && (
              <button
                type="button"
                onClick={() => setStartOpen(true)}
                className="ml-auto inline-flex items-center gap-1 rounded-md bg-primary px-2 py-1 text-[11px] font-medium text-primary-foreground"
              >
                <Play className="h-3 w-3" /> {t("Start run", "Run starten")}
              </button>
            )}
            {mayManageFlows && (
              <button
                type="button"
                onClick={() => onArchive(flow)}
                disabled={archiveFlow.isPending}
                className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-[11px] text-muted-foreground transition hover:border-destructive/50 hover:text-destructive disabled:opacity-50"
              >
                <Archive className="h-3 w-3" /> {t("Archive", "Archivieren")}
              </button>
            )}
            {startOpen && flowDto && (
              <StartFlowDialog
                open
                onOpenChange={setStartOpen}
                flowName={flowDto.name}
                versionId={flowDto.versionId}
                spec={flowDto.spec}
                agentName={agentName}
                onStarted={(started) => setOpenRun(started.id)}
              />
            )}
            <div
              className={cn(
                "flex overflow-hidden rounded-md border border-border",
                !mayManageFlows && !mayStartRuns && "ml-auto",
              )}
            >
              {(["canvas", "yaml"] as const).map((v) => (
                <button
                  key={v}
                  onClick={() => setView(v)}
                  className={cn(
                    "px-3 py-1 text-[11px] uppercase tracking-widest",
                    view === v ? "bg-primary/15 text-primary" : "text-muted-foreground",
                  )}
                >
                  {v}
                </button>
              ))}
            </div>
          </header>

          {view === "canvas" ? (
            <FlowCanvas flow={flow} problems={problems} />
          ) : (
            <pre className="overflow-x-auto bg-background/40 px-4 py-3 text-xs leading-relaxed">
              <code className="font-mono text-foreground/90">{flowToYaml(flow)}</code>
            </pre>
          )}
        </Panel>
      )}

      {/* Runs */}
      {flow && runs.length > 0 && (
        <section>
          <h3 className="mb-2 font-serif text-lg">Runs</h3>
          <Panel className="divide-y divide-border">
            {runs.map((r) => (
              <button
                key={r.id}
                onClick={() => setOpenRun(r.id === openRun ? null : r.id)}
                className="flex w-full items-center gap-3 px-4 py-3 text-left transition hover:bg-muted/30"
              >
                <div className="min-w-0 flex-1">
                  <div className="text-sm font-medium">{runLabel(r)}</div>
                </div>
                <RunStatusBadge status={r.status} />
                <RunPipelineMini run={r} />
                <ChevronRight
                  className={cn(
                    "h-4 w-4 text-muted-foreground transition",
                    openRun === r.id && "rotate-90 text-primary",
                  )}
                />
              </button>
            ))}
          </Panel>

          {run && (
            <RunDetail
              run={run}
              agentName={agentName}
              cancelling={cancelRun.isPending}
              onCancel={mayManageFlows ? () => onCancelRun(run) : undefined}
            />
          )}
        </section>
      )}
    </div>
  );
}

function StatusBadge({ s }: { s: FlowDef["status"] }) {
  const map = {
    active: { c: "var(--status-running)", label: "Active" },
    draft: { c: "var(--muted-foreground)", label: "Draft" },
    suspended: { c: "var(--status-error)", label: "Suspended" },
  }[s];
  return (
    <span
      className="inline-flex items-center gap-1 rounded-full border px-1.5 py-0.5 text-[10px]"
      style={{
        color: map.c,
        borderColor: `color-mix(in oklab, ${map.c} 35%, transparent)`,
        background: `color-mix(in oklab, ${map.c} 10%, transparent)`,
      }}
    >
      <span className="h-1.5 w-1.5 rounded-full" style={{ background: map.c }} />
      {map.label}
    </span>
  );
}

// Deterministic accent hue from a department's name, purely cosmetic --
// departments here only ever arrive as already-resolved display-name
// strings (see mapFlow), not ids, so there is no record to look up.
function hashHue(s: string): number {
  let h = 0;
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) % 360;
  return h;
}

function deptAccent(name: string): string {
  return `oklch(0.75 0.15 ${hashHue(name)})`;
}

function DeptChip({ id }: { id: string }) {
  const accent = deptAccent(id);
  return (
    <span
      className="inline-flex items-center gap-1 rounded-full border px-1.5 py-0.5 text-[10px]"
      style={{
        borderColor: `color-mix(in oklab, ${accent} 40%, transparent)`,
        color: accent,
        background: `color-mix(in oklab, ${accent} 10%, transparent)`,
      }}
    >
      <Building2 className="h-2.5 w-2.5" />
      {id}
    </span>
  );
}

function FlowCanvas({
  flow,
  problems,
}: {
  flow: FlowDef;
  problems: { stageId: string; message: string }[];
}) {
  const problemMap = useMemo(
    () => Object.fromEntries(problems.map((p) => [p.stageId, p.message])),
    [problems],
  );
  const t = useT();
  const rooms = flow.departments;

  return (
    <div className="p-6">
      <div className="mb-6 grid grid-cols-3 gap-4">
        {rooms.map((id) => {
          const accent = deptAccent(id);
          return (
            <div
              key={id}
              className="rounded-xl border border-border bg-background/40 p-3"
              style={{
                borderColor: `color-mix(in oklab, ${accent} 30%, var(--border))`,
              }}
            >
              <div className="flex items-center gap-2">
                <div
                  className="grid h-8 w-8 place-items-center rounded-md"
                  style={{
                    background: `color-mix(in oklab, ${accent} 22%, transparent)`,
                    color: accent,
                  }}
                >
                  <Building2 className="h-4 w-4" />
                </div>
                <div>
                  <div className="font-serif text-sm">{id}</div>
                  <div className="text-[10px] uppercase tracking-widest text-muted-foreground">
                    Room
                  </div>
                </div>
              </div>
            </div>
          );
        })}
      </div>

      <div className="space-y-3">
        {flow.stages.map((st) => {
          const invalid = problemMap[st.id];
          const srcAccent = deptAccent(st.sourceDept);
          const tgtAccent = deptAccent(st.targetDept);
          return (
            <div
              key={st.id}
              className={cn(
                "flex flex-wrap items-center gap-3 rounded-xl border bg-panel/60 p-3",
                invalid ? "border-[color:var(--status-error)]/50" : "border-border",
              )}
              title={invalid ?? ""}
            >
              <span
                className="rounded-md border border-border bg-background/40 px-2 py-1 text-xs"
                style={{ color: srcAccent }}
              >
                {st.sourceDept}
              </span>
              <ArrowRight
                className={cn(
                  "h-4 w-4",
                  invalid ? "text-[color:var(--status-error)]" : "text-muted-foreground",
                )}
              />
              <div className="flex min-w-0 flex-1 flex-col">
                <div className="flex items-center gap-2">
                  {st.kind && st.kind !== "handoff" ? (
                    <span className="font-mono text-xs">
                      {st.id} · {kindLabel(st.kind, t)}
                    </span>
                  ) : (
                    <span className="font-mono text-xs">{st.handoffType}</span>
                  )}
                  {st.kind === "agent" || st.kind === "for_each" ? (
                    <Bot className="h-3.5 w-3.5 text-primary" />
                  ) : st.gate === "approval" ? (
                    <ShieldCheck className="h-3.5 w-3.5 text-[color:var(--status-warning)]" />
                  ) : (
                    <Bolt className="h-3.5 w-3.5 text-primary" />
                  )}
                </div>
                <div className="mt-0.5 flex items-center gap-2 text-[10px] text-muted-foreground">
                  <Clock className="h-2.5 w-2.5" /> {st.timeout}
                </div>
                {st.repeat && (
                  <div className="mt-0.5 font-mono text-[10px] text-[color:var(--status-warning)]">
                    {t(
                      `↺ back to ${st.repeat.backTo} on ${st.repeat.when} (max ${st.repeat.max})`,
                      `↺ zurück zu ${st.repeat.backTo} bei ${st.repeat.when} (max. ${st.repeat.max})`,
                    )}
                  </div>
                )}
                {invalid && (
                  <div className="mt-1 text-[10px] text-[color:var(--status-error)]">{invalid}</div>
                )}
              </div>
              <span
                className="rounded-md border border-border bg-background/40 px-2 py-1 text-xs"
                style={{ color: tgtAccent }}
              >
                {st.targetDept}
              </span>
            </div>
          );
        })}

        {flow.compensations.map((c) => {
          return (
            <div
              key={c.from}
              className="flex flex-wrap items-center gap-3 rounded-xl border border-dashed p-3 text-xs"
              style={{
                borderColor: "color-mix(in oklab, #FF8A3D 55%, transparent)",
                background: "color-mix(in oklab, #FF8A3D 6%, transparent)",
                color: "#FF8A3D",
              }}
            >
              <AlertTriangle className="h-3.5 w-3.5" />
              <span>Compensation</span>
              <ArrowRight className="h-4 w-4" />
              <span className="font-mono">{c.type}</span>
              <ArrowRight className="h-4 w-4" />
              <span>{c.toDept}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

function RunPipelineMini({ run }: { run: FlowRunDTO }) {
  return (
    <div className="flex items-center gap-1">
      {run.stages.map((st, i) => (
        <span key={st.id} className="flex items-center gap-1">
          <span
            className={cn("h-2 w-6 rounded-full", st.status === "running" && "animate-pulse")}
            style={{
              background: stageStatusColor(st.status),
              opacity: st.status === "pending" || st.status === "skipped" ? 0.3 : 1,
            }}
          />
          {i < run.stages.length - 1 && (
            <span className="text-[10px] text-muted-foreground">·</span>
          )}
        </span>
      ))}
    </div>
  );
}

function RunDetail({
  run,
  agentName,
  cancelling,
  onCancel,
}: {
  run: FlowRunDTO;
  agentName: (id: string) => string;
  cancelling: boolean;
  /** Absent when the caller may not cancel (flow:manage). */
  onCancel?: () => void;
}) {
  const t = useT();
  const cancellable = !!onCancel && (run.status === "running" || run.status === "suspended");
  return (
    <Panel className="mt-3 p-4">
      <div className="mb-3 flex items-center justify-between gap-2">
        <div>
          <div className="font-serif text-base">{runLabel(run)}</div>
          <div className="text-[11px] text-muted-foreground">
            {t("Run", "Run")} · <RunStatusBadge status={run.status} />
          </div>
          {run.status === "running" && run.rounds && Object.keys(run.rounds).length > 0 && (
            <div className="mt-1">
              <RunRounds rounds={run.rounds} runStatus={run.status} />
            </div>
          )}
        </div>
        {cancellable && (
          <button
            type="button"
            onClick={onCancel}
            disabled={cancelling}
            className="inline-flex items-center gap-1 rounded-md border border-destructive/40 px-2.5 py-1 text-xs text-destructive transition hover:bg-destructive/10 disabled:opacity-50"
          >
            <Square className="h-3 w-3" /> {t("Cancel run", "Run abbrechen")}
          </button>
        )}
      </div>

      <div className="mb-4 flex flex-wrap items-center gap-2">
        {run.stages.map((st, i) => {
          const color = stageStatusColor(st.status);
          const done = st.status === "completed" || st.status === "approved";
          return (
            <span key={st.id} className="flex items-center gap-2">
              <span
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs",
                  st.status === "running" && "animate-pulse",
                )}
                style={{
                  color,
                  borderColor: `color-mix(in oklab, ${color} 40%, transparent)`,
                  background: `color-mix(in oklab, ${color} 10%, transparent)`,
                }}
              >
                {done && <CheckCircle2 className="h-3 w-3" />}
                {st.status === "waiting" && <ShieldCheck className="h-3 w-3" />}
                {st.id}
              </span>
              {i < run.stages.length - 1 && (
                <ArrowRight className="h-3 w-3 text-muted-foreground" />
              )}
            </span>
          );
        })}
      </div>

      <div className="mb-2 text-[10px] uppercase tracking-widest text-muted-foreground">
        {t("Stages", "Stufen")}
      </div>
      <FlowRunStages
        runId={run.id}
        stages={run.stages}
        runStatus={run.status}
        agentName={agentName}
      />
    </Panel>
  );
}

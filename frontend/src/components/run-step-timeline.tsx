// One run's steps, in order, in business language. The only timeline: the
// chat mounts it (conversation/live-timeline.tsx), the My Work activity widget
// mounts it, and the needs-me queue mounts it inside a row.
//
// INVARIANT (workplace design §3.2, this spec §2.4): a step never renders
// inside the message stream. Messages render text; this renders steps. A
// component that puts a tool call into a message list is a defect --
// src/test/steps-never-in-the-message-stream.test.ts enforces it.

import { useMemo, useState } from "react";
import {
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Loader2,
  PauseCircle,
  ShieldX,
  TriangleAlert,
} from "lucide-react";

import { ToolPhaseLine } from "@/components/conversation/tool-phase-line";
import { ContentWithheld } from "@/components/data-rights/content-withheld";
import { RunModelSteps, RunPreparation } from "@/components/run-reasoning";
import { modelSteps, runPreparation } from "@/lib/run-model-steps";
import {
  SLOW_START_TEXT,
  START_TEXT,
  isStartPhase,
  phaseLabel,
  useSlowStart,
} from "@/lib/run-start-phase";
import { formatMs } from "@/lib/format";
import type { LiveReasoning } from "@/lib/hooks";
import { useLang, useT } from "@/lib/i18n";
import { buildRunSteps, type RunStepRow, type StepState } from "@/lib/run-steps";
import { resolveToolLabel, useToolLabels } from "@/lib/tool-labels";
import { cn } from "@/lib/utils";

export interface TimelineRun {
  id: string;
  agentId?: string;
  state: string;
  steps: number;
  phase?: string | null;
  toolCalls: Array<Record<string, unknown>>;
  stepTimings?: Array<Record<string, unknown>>;
  liveReasoning?: LiveReasoning;
  /** Its steps are left out for this reader: how many and how long stays. */
  contentHidden?: boolean;
}

function StateGlyph({ state }: { state: StepState }) {
  const className = "mt-0.5 h-3.5 w-3.5 shrink-0";
  switch (state) {
    case "running":
      return (
        <Loader2 className={cn(className, "animate-spin text-[color:var(--status-running)]")} />
      );
    case "failed":
      return <TriangleAlert className={cn(className, "text-[color:var(--status-error)]")} />;
    case "denied":
      return <ShieldX className={cn(className, "text-[color:var(--status-error)]")} />;
    case "awaiting_approval":
      return <PauseCircle className={cn(className, "text-[color:var(--status-warning)]")} />;
    case "approved":
      return <CheckCircle2 className={cn(className, "text-muted-foreground")} />;
    default:
      return <CheckCircle2 className={cn(className, "text-[color:var(--status-success)]")} />;
  }
}

/** How a timeline looks: `list` (compact lines, the default) or `cards`
 *  (the Copilot work panel: one soft card per step, what happened in plain
 *  words with where and how long on a quiet line below). */
export type TimelineVariant = "list" | "cards";

function Row({
  row,
  agentId,
  variant = "list",
}: {
  row: RunStepRow;
  agentId?: string;
  variant?: TimelineVariant;
}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const args = Object.entries(row.args);
  const hasDetail = args.length > 0 || !!row.result || !!row.reason || !!row.phases;
  const cards = variant === "cards";
  const duration =
    row.state !== "running" && row.durationMs !== null ? formatMs(row.durationMs) : null;
  const meta = [row.connection, duration].filter(Boolean).join(" · ");

  return (
    <li className={cards ? "rounded-xl bg-muted px-2.5 py-2" : "px-3 py-1"}>
      <button
        type="button"
        onClick={() => hasDetail && setOpen((v) => !v)}
        className="flex w-full items-start gap-2 text-left"
        aria-expanded={hasDetail ? open : undefined}
      >
        <StateGlyph state={row.state} />
        {cards ? (
          <span className="min-w-0 flex-1">
            <span className="block break-words font-medium">{row.label}</span>
            {meta && <span className="block text-muted-foreground">{meta}</span>}
          </span>
        ) : (
          <span className="min-w-0 flex-1 truncate">{row.label}</span>
        )}
        {!cards && duration !== null && (
          <span className="shrink-0 tabular-nums text-muted-foreground">{duration}</span>
        )}
        {hasDetail &&
          (open ? (
            <ChevronDown className="mt-0.5 h-3.5 w-3.5 shrink-0 text-muted-foreground" />
          ) : (
            <ChevronRight className="mt-0.5 h-3.5 w-3.5 shrink-0 text-muted-foreground" />
          ))}
      </button>

      {open && (
        <div className="mt-1 space-y-2 border-l border-border pl-4">
          {args.length > 0 && (
            <dl className="space-y-0.5">
              {args.map(([key, value]) => (
                <div key={key} className="grid grid-cols-[minmax(0,8rem)_1fr] gap-2">
                  <dt className="truncate text-[10px] uppercase tracking-widest text-muted-foreground">
                    {key}
                  </dt>
                  <dd className="min-w-0 break-words font-mono text-[11px]">
                    {typeof value === "object" && value !== null
                      ? JSON.stringify(value)
                      : String(value)}
                  </dd>
                </div>
              ))}
            </dl>
          )}

          {row.reason && (
            <p className="text-[11px] text-[color:var(--status-warning)]">
              {row.state === "approved"
                ? t(
                    "Approved by a person, but not carried out in this run.",
                    "Von einem Menschen freigegeben, aber in diesem Lauf nicht ausgeführt.",
                  )
                : row.state === "awaiting_approval"
                  ? t(
                      `Waiting for a decision: ${row.reason}`,
                      `Wartet auf eine Entscheidung: ${row.reason}`,
                    )
                  : t(`Not allowed: ${row.reason}`, `Nicht erlaubt: ${row.reason}`)}
            </p>
          )}

          {row.result && (
            <div>
              <div className="text-[10px] uppercase tracking-widest text-muted-foreground">
                {t("What came back", "Was zurückkam")}
              </div>
              <p className="mt-0.5 whitespace-pre-wrap break-words font-mono text-[11px] text-muted-foreground">
                {row.result}
              </p>
              {row.resultShortened && (
                <p className="mt-0.5 text-[10px] text-muted-foreground">
                  {t(
                    "Shortened — only the first part of a result is kept.",
                    "Gekürzt — es wird nur der Anfang eines Ergebnisses gespeichert.",
                  )}
                  {agentId && (
                    <>
                      {" "}
                      <a href={`/agents/${agentId}`} className="text-primary hover:underline">
                        {t("Open the agent", "Agenten öffnen")}
                      </a>
                    </>
                  )}
                </p>
              )}
            </div>
          )}

          {row.phases && (
            <div className="text-[11px]">
              <ToolPhaseLine phases={row.phases} />
            </div>
          )}
        </div>
      )}
    </li>
  );
}

function Group({
  rows,
  connection,
  agentId,
  variant = "list",
}: {
  rows: RunStepRow[];
  connection: string | null;
  agentId?: string;
  variant?: TimelineVariant;
}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const cards = variant === "cards";

  // A group of one is a row, not a group -- collapsing it would hide a step
  // behind a header that says the same thing.
  if (rows.length === 1) return <Row row={rows[0]} agentId={agentId} variant={variant} />;

  return (
    <li>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className={cn(
          "flex w-full items-center gap-2 text-left text-muted-foreground",
          cards ? "px-1 py-1" : "px-3 py-1",
        )}
        aria-expanded={open}
      >
        {open ? (
          <ChevronDown className="h-3.5 w-3.5 shrink-0" />
        ) : (
          <ChevronRight className="h-3.5 w-3.5 shrink-0" />
        )}
        <span className="min-w-0 flex-1 truncate">
          {connection
            ? t(`${connection} · ${rows.length} actions`, `${connection} · ${rows.length} Aktionen`)
            : t(`${rows.length} actions`, `${rows.length} Aktionen`)}
        </span>
      </button>
      {open && (
        <ul className={cards ? "space-y-1.5" : "border-l border-border pl-2"}>
          {rows.map((row) => (
            <Row key={row.key} row={row} agentId={agentId} variant={variant} />
          ))}
        </ul>
      )}
    </li>
  );
}

/** The technical side of a run -- how long it prepared, what each model
 *  step used against its token budget, the model's reasoning -- behind one
 *  "Details" row, closed by default: the steps above say what happened in
 *  plain words, this is for whoever wants the numbers. Nothing when the run
 *  recorded none of it. */
function TechnicalDetails({ run, live }: { run: TimelineRun; live: boolean }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const prep = runPreparation(run.stepTimings);
  const hasLiveReasoning = live && !!run.liveReasoning?.text;
  if (
    (!prep || prep.totalMs < 500) &&
    modelSteps(run.stepTimings).length === 0 &&
    !hasLiveReasoning
  )
    return null;
  return (
    <div className="px-3 pb-2" data-testid="run-technical-details">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex items-center gap-1.5 text-muted-foreground hover:text-foreground"
        aria-expanded={open}
      >
        {open ? (
          <ChevronDown className="h-3.5 w-3.5 shrink-0" />
        ) : (
          <ChevronRight className="h-3.5 w-3.5 shrink-0" />
        )}
        {t("Details", "Details")}
      </button>
      {open && (
        <div className="mt-1.5 space-y-2 border-l border-border pl-3">
          <RunPreparation stepTimings={run.stepTimings} />
          <RunModelSteps
            stepTimings={run.stepTimings}
            liveReasoning={run.liveReasoning}
            live={live}
          />
        </div>
      )}
    </div>
  );
}

export function RunStepTimeline({
  run,
  defaultOpen = false,
  className,
  variant = "list",
}: {
  run: TimelineRun;
  defaultOpen?: boolean;
  className?: string;
  variant?: TimelineVariant;
}) {
  const cards = variant === "cards";
  const t = useT();
  const { lang } = useLang();
  const [open, setOpen] = useState(defaultOpen);

  // One connection per run in practice (a run is bound to one), taken from
  // the calls themselves rather than from the run: the record is what the
  // label has to match.
  const connection = useMemo(
    () =>
      (run.toolCalls.find((call) => typeof call.connection === "string" && call.connection !== "")
        ?.connection as string | undefined) ?? null,
    [run.toolCalls],
  );
  const { data: catalogue } = useToolLabels(connection);

  const steps = useMemo(
    () =>
      buildRunSteps({
        state: run.state,
        steps: run.steps,
        toolCalls: run.toolCalls,
        stepTimings: run.stepTimings,
        label: (call) => resolveToolLabel(call, catalogue, t, lang),
      }),
    [run.state, run.steps, run.toolCalls, run.stepTimings, catalogue, t, lang],
  );

  // Before the first step of an isolated run: the workspace is starting, not
  // "working · provisioning · step 0" (components/run-start-phase.tsx).
  const starting = steps.live && isStartPhase(run.phase);
  const slowStart = useSlowStart(starting);
  const summary = starting
    ? t(START_TEXT.en, START_TEXT.de)
    : steps.live
      ? run.phase
        ? t(
            `Working · ${phaseLabel(run.phase, t)} · step ${steps.stepCount}`,
            `Arbeitet · ${phaseLabel(run.phase, t)} · Schritt ${steps.stepCount}`,
          )
        : t(`Working · step ${steps.stepCount}`, `Arbeitet · Schritt ${steps.stepCount}`)
      : t(
          `${steps.stepCount} steps${steps.totalDurationMs !== null ? ` · ${formatMs(steps.totalDurationMs)}` : ""}`,
          `${steps.stepCount} Schritte${steps.totalDurationMs !== null ? ` · ${formatMs(steps.totalDurationMs)}` : ""}`,
        );

  if (run.contentHidden) {
    return (
      <div className={cn("px-3 py-1.5 text-xs", className)} data-testid="run-step-timeline">
        <div className="flex items-center gap-2">
          {steps.live && <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />}
          <span className="min-w-0 flex-1 truncate">{summary}</span>
        </div>
        <ContentWithheld className="text-xs" />
      </div>
    );
  }

  return (
    <div className={cn("text-xs", className)} data-testid="run-step-timeline">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-2 px-3 py-1.5 text-left"
        aria-expanded={open}
      >
        {steps.live ? (
          <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />
        ) : (
          <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-[color:var(--status-success)]" />
        )}
        <span className="min-w-0 flex-1 truncate">{summary}</span>
        <span className="shrink-0 text-muted-foreground">
          {open ? t("hide", "ausblenden") : t("show", "anzeigen")}
        </span>
      </button>
      {slowStart && (
        <p className="px-3 pb-1.5 pl-9 text-muted-foreground">
          {t(SLOW_START_TEXT.en, SLOW_START_TEXT.de)}
        </p>
      )}

      {open && (
        <>
          {steps.detailUnavailable && (
            <p className="px-3 pb-2 text-muted-foreground">
              {t(
                "Step detail is not available for this run.",
                "Für diesen Lauf liegen keine Einzelschritte vor.",
              )}
            </p>
          )}
          {steps.truncated > 0 && (
            <p className="px-3 pb-1 text-muted-foreground">
              {t(
                `${steps.truncated} earlier steps are not shown.`,
                `${steps.truncated} frühere Schritte werden nicht gezeigt.`,
              )}
            </p>
          )}
          <ul className={cards ? "space-y-1.5 px-3 pb-2" : "pb-2"}>
            {steps.groups
              ? steps.groups.map((g, i) => (
                  <Group
                    key={`${g.connection ?? "core"}-${i}`}
                    rows={g.rows}
                    connection={g.connection}
                    agentId={run.agentId}
                    variant={variant}
                  />
                ))
              : steps.rows.map((row) => (
                  <Row key={row.key} row={row} agentId={run.agentId} variant={variant} />
                ))}
            {steps.live && (
              <li
                className={cn(
                  "flex items-center gap-2 text-muted-foreground",
                  cards ? "px-2.5 py-1" : "px-3 py-1",
                )}
              >
                <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />
                <span className="min-w-0 flex-1 truncate">{t("Working…", "Arbeitet …")}</span>
              </li>
            )}
          </ul>
          <TechnicalDetails run={run} live={steps.live} />
        </>
      )}
    </div>
  );
}

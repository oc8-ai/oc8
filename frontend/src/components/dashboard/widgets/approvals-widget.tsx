import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { toast } from "sonner";
import {
  AlertTriangle,
  ArrowRight,
  Check,
  ChevronLeft,
  ChevronRight,
  ExternalLink,
  HelpCircle,
  KeyRound,
  Send,
  ShieldCheck,
  Sparkles,
  Workflow,
  XCircle,
} from "lucide-react";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { AgentAvatar } from "@/components/agent-avatar";
import { formatReasonContext } from "@/lib/approval-reason";
import { AgentBuilderCard } from "@/components/conversation/agent-builder-card";
import { DiscussWithCopilot } from "@/components/conversation/discuss-with-copilot";
import { HeldFilePreview } from "@/components/conversation/held-file-preview";
import { ApprovalRuleSuggestion } from "@/components/guardrails/rule-suggestion";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import {
  useAnswerClarification,
  useApprovals,
  useClarifications,
  useDecideApproval,
  mayActOn,
  useStanding,
  type Approval,
  type Clarification,
} from "@/lib/hooks";
import { builderRefusalCode, builderRefusalText } from "@/lib/agent-builder-api";
import { alwaysAllowChoice } from "@/lib/always-allow";
import { useKeptSuggestion } from "@/lib/guardrails-api";
import { haptic } from "@/lib/haptics";
import { ApprovedSystemChanged } from "@/components/connections/system-changed-notice";
import { ContentWithheld } from "@/components/data-rights/content-withheld";
import { useApprovalWithheldText, useWithheldText } from "@/lib/content-withheld";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import type { QuestionAnswers, QuestionDTO } from "@/lib/conversation-api";
import type { ComponentProps } from "react";
import { useWidgetLabel } from "@/components/dashboard/widget-labels";
import { WidgetTitle } from "@/components/dashboard/widget-title";

// --------------------------------------------------------------------- model
// Kind, Row, DecidedRow, TENANT_WIDE, approvalRow, clarificationRow,
// relativeAge, mayActOn, ViewOnlyBecause, Pill, the
// kind/department filters, and the "Decided by you" list are carried over
// from the pre-dashboard `workspace.tsx` (git history), which had them
// inline rather than in a dedicated widget component.

type Kind = "approval" | "clarification";

interface Row {
  kind: Kind;
  id: string;
  title: string;
  /** `null` for a flow's question, which no agent asked. */
  agentId: string | null;
  agentName: string;
  departmentId: string | null;
  departmentName: string;
  amount: string | null;
  createdAt: string;
}

interface DecidedRow {
  id: string;
  kind: Kind;
  title: string;
  outcome: "approved" | "rejected" | "answered";
}

const TENANT_WIDE = "__tenant_wide__";

function approvalRow(a: Approval, withheld: (a: Approval) => string): Row {
  return {
    kind: "approval",
    id: a.id,
    title: a.contentHidden ? withheld(a) : a.title,
    agentId: a.agentId,
    agentName: a.agentName || a.agentId || "",
    departmentId: a.departmentId ?? null,
    departmentName: a.departmentName ?? "",
    amount: a.amount ?? null,
    createdAt: a.createdAt ?? "",
  };
}

function clarificationRow(c: Clarification, withheld: string): Row {
  return {
    kind: "clarification",
    id: c.id,
    title: c.contentHidden ? withheld : c.question,
    agentId: c.agentId,
    agentName: c.agentName || c.agentId,
    departmentId: c.departmentId,
    departmentName: c.departmentName,
    amount: null,
    createdAt: c.createdAt,
  };
}

/** Who asks: the agent's picture, or a flow's mark for a flow's question,
 *  which no agent asked (`agentId` null) and so has no picture to seed. */
function AskerAvatar({
  agentId,
  size,
  squircle = false,
}: {
  agentId: string | null;
  size: number;
  squircle?: boolean;
}) {
  if (agentId) {
    return (
      <AgentAvatar
        seed={agentId}
        size={size}
        background={squircle ? "squircle" : "circle"}
        ariaHidden
      />
    );
  }
  return (
    <span
      aria-hidden
      className="flex shrink-0 items-center justify-center rounded-md bg-muted text-muted-foreground"
      style={{ width: `${size / 16}rem`, height: `${size / 16}rem` }}
    >
      <Workflow style={{ width: `${size / 32}rem`, height: `${size / 32}rem` }} />
    </span>
  );
}

/** Relative age from an ISO timestamp. Empty for an empty or unparseable one —
 *  a row that says "0m" because a field was blank is a row that lies about how
 *  long somebody has been waiting. */
function relativeAge(iso: string): string {
  if (!iso) return "";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "";
  const mins = Math.max(0, Math.round((Date.now() - then) / 60000));
  if (mins < 60) return `${mins}m`;
  const hrs = Math.round(mins / 60);
  if (hrs < 24) return `${hrs}h`;
  return `${Math.round(hrs / 24)}d`;
}

type ViewOnlyBecause = "role" | "seat";

// ---------------------------------------------------------------- the widget

// Every widget draws its own one-line title; the frame only adds a header in
// edit mode. The body keeps its own loading/empty/error branches.
export function ApprovalsWidget(props: ComponentProps<typeof ApprovalsWidgetBody>) {
  const title = useWidgetLabel("approvals");
  return (
    <div className="flex h-full flex-col">
      <WidgetTitle title={title} />
      <div className="min-h-0 flex-1 overflow-hidden">
        <ApprovalsWidgetBody {...props} />
      </div>
    </div>
  );
}

export function ApprovalsWidgetBody({
  initialSelectedId,
  initialIsQuestion = false,
  inline = false,
}: {
  config: Record<string, unknown>;
  onConfigChange: (config: Record<string, unknown>) => void;
  initialSelectedId?: string;
  /** The linked item is a question (`?question=`): the note about it already
   *  being handled says so. */
  initialIsQuestion?: boolean;
  /** Show an opened item in place of the list, with a way back, instead of
   *  in a dialog: for a side panel (`MyWorkSheet`), where a dialog over it
   *  would cover what the person is working on. */
  inline?: boolean;
}) {
  const t = useT();
  const standing = useStanding();

  const approvalsQuery = useApprovals("pending");
  const clarificationsQuery = useClarifications();
  const withheld = useWithheldText();
  const ofApproval = useApprovalWithheldText();
  const approvals = useMemo(() => approvalsQuery.data ?? [], [approvalsQuery.data]);
  const clarifications = useMemo(() => clarificationsQuery.data ?? [], [clarificationsQuery.data]);

  const [selectedId, setSelectedId] = useState<string | null>(initialSelectedId ?? null);
  const [kindFilter, setKindFilter] = useState<"all" | Kind>("all");
  const [deptFilter, setDeptFilter] = useState<string | null>(null);
  const [decided, setDecided] = useState<DecidedRow[]>([]);
  // A just-decided item stays in the queue for ~600 ms with its check (or
  // cross) before it leaves. The decision is already sent by then.
  const [leaving, setLeaving] = useState<
    { row: Row; outcome: DecidedRow["outcome"]; index: number }[]
  >([]);
  const timers = useRef<number[]>([]);
  useEffect(() => {
    const pending = timers.current;
    return () => pending.forEach((id) => window.clearTimeout(id));
  }, []);

  const decide = useDecideApproval();
  const answer = useAnswerClarification();

  const decidedIds = useMemo(() => new Set(decided.map((d) => d.id)), [decided]);

  const rows = useMemo(() => {
    const all = [
      ...approvals.map((a) => approvalRow(a, ofApproval)),
      ...clarifications.map((c) => clarificationRow(c, withheld)),
    ].filter((r) => !decidedIds.has(r.id));
    return all.sort((a, b) => b.createdAt.localeCompare(a.createdAt) || b.id.localeCompare(a.id));
  }, [approvals, clarifications, decidedIds, withheld, ofApproval]);

  // The departments worth offering as a filter are the ones with work in
  // them, not every department that exists: a filter option that always
  // shows an empty list is furniture, and the employee cannot read
  // /departments anyway.
  const departmentOptions = useMemo(() => {
    const seen = new Map<string, string>();
    for (const r of rows) {
      const key = r.departmentId ?? TENANT_WIDE;
      if (!seen.has(key)) seen.set(key, r.departmentName);
    }
    return [...seen.entries()].map(([id, name]) => ({ id, name }));
  }, [rows]);

  // A department filter only counts while its pill is on screen. Deciding
  // the last item in a department drops it out of `departmentOptions`, and
  // the pill row disappears entirely once one department is left —
  // without this the filter would go on excluding rows with no visible
  // control to clear it.
  const activeDept =
    deptFilter && departmentOptions.length > 1 && departmentOptions.some((d) => d.id === deptFilter)
      ? deptFilter
      : null;

  const filtered = useMemo(
    () =>
      rows.filter((r) => {
        if (kindFilter !== "all" && r.kind !== kindFilter) return false;
        if (activeDept && (r.departmentId ?? TENANT_WIDE) !== activeDept) return false;
        return true;
      }),
    [rows, kindFilter, activeDept],
  );

  // A just-decided row keeps its place (disabled, with its check) until it
  // leaves; the list does not shift under the person's thumb.
  const displayed = useMemo(() => {
    const list: { row: Row; outcome?: DecidedRow["outcome"] }[] = filtered.map((row) => ({ row }));
    for (const l of [...leaving].sort((x, y) => x.index - y.index)) {
      list.splice(Math.min(l.index, list.length), 0, { row: l.row, outcome: l.outcome });
    }
    return list;
  }, [filtered, leaving]);

  const current = rows.find((r) => r.id === selectedId) ?? null;
  const currentApproval =
    current?.kind === "approval" ? (approvals.find((a) => a.id === current.id) ?? null) : null;
  const currentClarification =
    current?.kind === "clarification"
      ? (clarifications.find((c) => c.id === current.id) ?? null)
      : null;

  // A link (a tapped push) named an item that is no longer waiting: decided
  // elsewhere, or answered on another device. Only said once both queues
  // have loaded -- before that, every id is "not there yet". An item decided
  // right here is gone from the queue too, but that is no news to the person.
  const linkedItemGone =
    initialSelectedId !== undefined &&
    approvalsQuery.data !== undefined &&
    clarificationsQuery.data !== undefined &&
    !decidedIds.has(initialSelectedId) &&
    !rows.some((r) => r.id === initialSelectedId);

  const viewOnlyBecause: ViewOnlyBecause =
    standing.unrestricted && !standing.decidesEverywhere ? "role" : "seat";

  const loadError =
    (standing.unassigned ? null : approvalsQuery.error) ?? clarificationsQuery.error;
  const loading = approvalsQuery.isPending || clarificationsQuery.isPending || standing.pending;

  async function onDecide(
    a: Approval,
    decision: "approve" | "reject",
    reason: string,
    option: string | null,
    alwaysAllow = false,
  ) {
    try {
      const result = await decide.mutateAsync({
        approvalId: a.id,
        decision,
        reason,
        option,
        ...(alwaysAllow ? { alwaysAllow: true } : {}),
        // The pane said it adds a rule to the agent: ask for exactly that.
        ...(alwaysAllow && a.alwaysAllowAsRule ? { asRule: true } : {}),
      });
      if (result?.resumed === false) {
        toast.warning(
          decision === "approve"
            ? t(
                "Recorded — but the agent's run could not be resumed, so the action never ran",
                "Erfasst — aber der Lauf des Agenten konnte nicht fortgesetzt werden, die Aktion wurde also nie ausgeführt",
              )
            : t(
                "Recorded — the run was already gone, so there was nothing to stop",
                "Erfasst — der Lauf war bereits beendet, es gab also nichts mehr zu stoppen",
              ),
        );
      } else {
        toast.success(
          decision === "approve" ? t("Approved", "Zugestimmt") : t("Rejected", "Abgelehnt"),
        );
      }
      // A rule was asked for, but the server made the person's own standing
      // approval instead: an agent rule answers `rulePending` (true/false),
      // a personal approval leaves it out.
      if (
        decision === "approve" &&
        alwaysAllow &&
        a.alwaysAllowAsRule &&
        result != null &&
        result.rulePending == null
      ) {
        toast.info(
          t(
            "Saved as a personal approval – this action already has a rule",
            "Als persönliche Erlaubnis gespeichert – auf diese Aktion gibt es schon eine Regel",
          ),
        );
      }
      const outcome = decision === "approve" ? "approved" : "rejected";
      haptic(decision === "approve" ? "success" : "warning");
      const index = filtered.findIndex((r) => r.id === a.id);
      const leavingRow = index >= 0 ? filtered[index] : undefined;
      if (leavingRow) {
        setLeaving((prev) => [...prev, { row: leavingRow, outcome, index }]);
        timers.current.push(
          window.setTimeout(() => setLeaving((prev) => prev.filter((l) => l.row.id !== a.id)), 600),
        );
      }
      setDecided((prev) => [{ id: a.id, kind: "approval", title: a.title, outcome }, ...prev]);
      setSelectedId(null);
    } catch (e) {
      const code = builderRefusalCode(e);
      toast.error(
        code
          ? builderRefusalText(code, null, t)
          : e instanceof Error
            ? e.message
            : t("Could not record the decision", "Entscheidung konnte nicht erfasst werden"),
      );
    }
  }

  async function onAnswer(
    c: Clarification,
    answerValue: { text?: string; answers?: QuestionAnswers },
  ) {
    try {
      await answer.mutateAsync({
        clarificationId: c.id,
        answer: answerValue.text,
        answers: answerValue.answers,
      });
      toast.success(t("Answer sent", "Antwort gesendet"));
      setDecided((prev) => [
        { id: c.id, kind: "clarification", title: c.question, outcome: "answered" },
        ...prev,
      ]);
      setSelectedId(null);
    } catch (e) {
      toast.error(
        e instanceof Error
          ? e.message
          : t("Could not send the answer", "Antwort konnte nicht gesendet werden"),
      );
    }
  }

  // "Nothing is waiting for you" and "nobody has assigned you to a
  // department" are the same blank screen otherwise, and one of them is the
  // system working while the other is a person locked out of their own job.
  // Work of their own Oscar can still ask them alone.
  if (standing.unassigned && clarifications.length === 0) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2 p-4 text-center">
        <div className="grid h-9 w-9 place-items-center rounded-full bg-[color:var(--status-warning)]/15 text-[color:var(--status-warning)]">
          <KeyRound className="h-4.5 w-4.5" />
        </div>
        <div className="text-sm font-medium">
          {t("You are not assigned to a department", "Du bist keiner Abteilung zugeordnet")}
        </div>
        <p className="max-w-xs text-xs text-muted-foreground">
          {t(
            "Ask an administrator to add you — your queue appears the moment they do.",
            "Bitte einen Administrator, dich einzutragen — deine Liste erscheint, sobald das geschehen ist.",
          )}
        </p>
        {/* A plain anchor, not the router's `Link` -- this is the only spot
            in any widget that navigates away, and pulling in a router
            context is not worth it for one link out of a grid tile. */}
        <a
          href="/governance"
          className="mt-1 inline-flex items-center gap-1 text-xs text-primary hover:underline"
        >
          {t("What may I do?", "Was darf ich?")} <ArrowRight className="h-3 w-3" />
        </a>
      </div>
    );
  }

  const pane =
    currentApproval?.contentHidden && !currentApproval.ownWithheld ? (
      <WithheldApprovalPane key={currentApproval.id} approval={currentApproval} />
    ) : currentApproval ? (
      <ApprovalPane
        key={currentApproval.id}
        approval={currentApproval}
        mayAct={currentClarification.mayAnswer}
        seated={mayActOn(
          standing.seats,
          standing.decidesEverywhere,
          currentApproval.departmentId ?? null,
        )}
        viewOnlyBecause={viewOnlyBecause}
        busy={decide.isPending}
        onDecide={onDecide}
      />
    ) : currentClarification ? (
      <ClarificationPane
        key={currentClarification.id}
        clarification={currentClarification}
        mayAct={mayActOn(
          standing.seats,
          standing.decidesEverywhere,
          currentClarification.departmentId,
        )}
        viewOnlyBecause={viewOnlyBecause}
        busy={answer.isPending}
        onAnswer={onAnswer}
      />
    ) : null;

  if (inline && pane) {
    return (
      <div className="flex h-full flex-col overflow-hidden">
        <button
          type="button"
          onClick={() => setSelectedId(null)}
          className="inline-flex min-h-11 items-center gap-1 self-start px-2 text-sm text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <ChevronLeft className="h-4 w-4" />
          {t("Back to the list", "Zurück zur Liste")}
        </button>
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-md border border-border">
          {pane}
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-full flex-col overflow-hidden">
      {loadError && (
        <div className="flex items-start gap-2 px-3 py-2 text-xs">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[color:var(--status-error)]" />
          <div>
            <div>
              {t("Your queue could not be loaded", "Deine Liste konnte nicht geladen werden")}
            </div>
            {/* Named rather than swallowed: an empty list drawn over a
                failed fetch is the screen telling somebody there is
                nothing to do. */}
            <div className="mt-0.5 text-muted-foreground">
              {loadError instanceof Error ? loadError.message : String(loadError)}
            </div>
          </div>
        </div>
      )}

      {linkedItemGone && (
        <div role="status" className="flex items-start gap-2 px-3 py-2 text-xs">
          <Check className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[color:var(--status-running)]" />
          <div>
            {initialIsQuestion
              ? t("This question has already been handled.", "Diese Rückfrage ist schon erledigt.")
              : t("This approval has already been handled.", "Diese Freigabe ist schon erledigt.")}
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-1.5 px-2 py-1.5">
        <Pill active={kindFilter === "all"} onClick={() => setKindFilter("all")}>
          {t("All", "Alles")}
        </Pill>
        <Pill active={kindFilter === "approval"} onClick={() => setKindFilter("approval")}>
          {t("Approvals", "Freigaben")}
        </Pill>
        <Pill
          active={kindFilter === "clarification"}
          onClick={() => setKindFilter("clarification")}
        >
          {t("Questions", "Rückfragen")}
        </Pill>
        {/* A picker over one department is furniture, so it only appears
            when there is actually something to tell apart. */}
        {departmentOptions.length > 1 && (
          <>
            <span className="mx-0.5 h-3.5 w-px bg-border" />
            <Pill active={activeDept === null} onClick={() => setDeptFilter(null)}>
              {t("Every department", "Alle Abteilungen")}
            </Pill>
            {departmentOptions.map((d) => (
              <Pill key={d.id} active={activeDept === d.id} onClick={() => setDeptFilter(d.id)}>
                {d.id === TENANT_WIDE
                  ? t("Company-wide", "Unternehmensweit")
                  : d.name || t("Unnamed department", "Unbenannte Abteilung")}
              </Pill>
            ))}
          </>
        )}
      </div>

      <div className="flex-1 overflow-y-auto">
        <div className="divide-y divide-border">
          {displayed.length === 0 && !loadError && (
            <div className="flex flex-col items-center gap-2 px-4 py-8 text-center">
              <Sparkles className="h-5 w-5 text-primary" />
              <div className="text-sm">
                {loading
                  ? t("Loading…", "Wird geladen…")
                  : rows.length > 0
                    ? t(
                        "Nothing under this filter. Your other departments still have work.",
                        "Unter diesem Filter nichts. In deinen anderen Abteilungen liegt noch Arbeit.",
                      )
                    : t("Nothing is waiting for you.", "Nichts wartet auf dich.")}
              </div>
            </div>
          )}
          {displayed.map(({ row: r, outcome }) => (
            <QueueRow
              key={r.id}
              row={r}
              active={r.id === selectedId}
              showDepartment={departmentOptions.length > 1}
              outcome={outcome}
              onOpen={() => setSelectedId(r.id)}
            />
          ))}
        </div>

        {decided.length > 0 && (
          <div className="divide-y divide-border border-t border-border">
            <div className="px-3 py-1.5 text-[10px] uppercase tracking-widest text-muted-foreground">
              {t("Decided by you", "Von dir entschieden")}
            </div>
            {decided.map((d) => (
              <div key={d.id} className="flex flex-wrap items-center gap-2 px-3 py-2 text-xs">
                <span
                  className={cn(
                    "grid h-4 w-4 shrink-0 place-items-center rounded-full text-[9px]",
                    d.outcome === "rejected"
                      ? "bg-[color:var(--status-error)]/15 text-[color:var(--status-error)]"
                      : "bg-[color:var(--status-running)]/15 text-[color:var(--status-running)]",
                  )}
                >
                  {d.outcome === "rejected" ? "✕" : "✓"}
                </span>
                <span className="min-w-0 flex-1 truncate text-muted-foreground">{d.title}</span>
                {d.kind === "approval" && d.outcome === "approved" && (
                  <ApprovedSystemChanged approvalId={d.id} />
                )}
              </div>
            ))}
          </div>
        )}
      </div>

      {!inline && (
        <Dialog open={current !== null} onOpenChange={(open) => !open && setSelectedId(null)}>
          {/* The dialog bounds its own height and lays its pane out as a column:
            the pane's body scrolls, its decision bar stays below it. */}
          <DialogContent className="flex max-h-[85dvh] max-w-2xl flex-col gap-0 overflow-hidden p-0">
            <DialogHeader className="sr-only">
              <DialogTitle>{current?.title ?? ""}</DialogTitle>
            </DialogHeader>
            {pane}
          </DialogContent>
        </Dialog>
      )}
    </div>
  );
}

function Pill({
  active,
  onClick,
  children,
}: {
  active: boolean;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        "rounded-full border px-2 py-0.5 text-[11px] transition",
        active
          ? "border-primary/50 bg-primary/10 text-primary"
          : "border-border bg-panel text-muted-foreground hover:text-foreground",
      )}
    >
      {children}
    </button>
  );
}

// ------------------------------------------------------------------ the list
// QueueRow, ApprovalPane, ArgumentValue, ClarificationPane are verbatim from
// the old workspace.tsx (pre-rewrite lines 565-1019), with one change: each
// pane's outer wrapper is a `flex min-h-0 flex-1 flex-col` column that fills
// the height-bounded Dialog: the body scrolls (`min-h-0 flex-1
// overflow-y-auto`, padded at the bottom) and the decision bar is its own
// row below it -- never `sticky` inside an unbounded box, where it floated
// over the middle of the content.

/** The check (approved) or cross (rejected) drawn over a row that was just decided. */
function DecisionMark({ outcome }: { outcome: DecidedRow["outcome"] }) {
  const rejected = outcome === "rejected";
  return (
    <span
      data-testid="decision-mark"
      aria-hidden
      className="absolute inset-0 z-10 grid place-items-center bg-background/80"
    >
      <span
        className={cn(
          "decision-pop grid size-9 place-items-center rounded-full",
          rejected
            ? "bg-[color:var(--status-error)]/15 text-[color:var(--status-error)]"
            : "bg-[color:var(--status-running)]/15 text-[color:var(--status-running)]",
        )}
      >
        <svg
          viewBox="0 0 24 24"
          className="size-5"
          fill="none"
          stroke="currentColor"
          strokeWidth="2.5"
          strokeLinecap="round"
          strokeLinejoin="round"
        >
          {rejected ? (
            <path className="decision-draw" d="M7 7l10 10M17 7L7 17" pathLength="24" />
          ) : (
            <path className="decision-draw" d="M5 12.5l4.5 4.5L19 7.5" pathLength="24" />
          )}
        </svg>
      </span>
    </span>
  );
}

function QueueRow({
  row,
  active,
  showDepartment,
  outcome,
  onOpen,
}: {
  row: Row;
  active: boolean;
  showDepartment: boolean;
  /** Set while a decided row is on its way out: shows the check or cross. */
  outcome?: DecidedRow["outcome"];
  onOpen: () => void;
}) {
  const t = useT();
  const age = relativeAge(row.createdAt);
  return (
    <button
      type="button"
      onClick={onOpen}
      disabled={!!outcome}
      data-outcome={outcome}
      className={cn(
        "relative flex w-full items-start gap-3 px-4 py-3 text-left transition",
        active ? "bg-primary/5" : "hover:bg-muted/30",
        outcome && "decision-leave",
      )}
    >
      {outcome && <DecisionMark outcome={outcome} />}
      <AskerAvatar agentId={row.agentId} size={36} squircle />
      <span className="min-w-0 flex-1">
        <span className="flex items-center gap-2">
          {row.kind === "clarification" ? (
            <HelpCircle className="h-3.5 w-3.5 shrink-0 text-primary" />
          ) : (
            <ShieldCheck className="h-3.5 w-3.5 shrink-0 text-[color:var(--status-warning)]" />
          )}
          <span className="truncate text-sm font-medium">{row.title}</span>
          {row.amount && (
            <span className="shrink-0 rounded-full border border-border bg-background/60 px-1.5 py-0.5 font-mono text-[10px] tabular-nums">
              {row.amount}
            </span>
          )}
        </span>
        <span className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
          <span className="truncate">{row.agentId ? row.agentName : t("Flow", "Flow")}</span>
          {showDepartment && (
            <>
              <span>·</span>
              <span className="truncate">
                {row.departmentId
                  ? row.departmentName || t("Unnamed department", "Unbenannte Abteilung")
                  : t("Company-wide", "Unternehmensweit")}
              </span>
            </>
          )}
          {age && (
            <>
              <span>·</span>
              <span>{age}</span>
            </>
          )}
        </span>
      </span>
      <ChevronRight
        className={cn("mt-1 h-4 w-4 shrink-0", active ? "text-primary" : "text-muted-foreground")}
      />
    </button>
  );
}

export function isHttpUrl(url: string | null | undefined): url is string {
  return !!url && (url.startsWith("http://") || url.startsWith("https://"));
}

/** A link out to a record in a connected system. Only http(s) reaches here:
 *  the server already refuses anything else, and this is the second guard
 *  against a `javascript:` URI in an `href`. */
export function RecordLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="mr-3 mt-2 inline-flex items-center gap-1.5 text-xs text-primary underline-offset-2 hover:underline"
    >
      {children}
    </a>
  );
}

/** Who asks, and where. */
function ApprovalAsker({ approval }: { approval: Approval }) {
  const t = useT();
  return (
    <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
      <AskerAvatar agentId={approval.agentId} size={20} />
      <span className="font-medium text-foreground">
        {approval.agentId ? approval.agentName || approval.agentId : t("Flow", "Flow")}
      </span>
      {approval.departmentName && (
        <>
          <ArrowRight className="h-3 w-3" />
          <span>{approval.departmentName}</span>
        </>
      )}
      {approval.taskTitle && (
        <>
          <ArrowRight className="h-3 w-3" />
          <span className="truncate">{approval.taskTitle}</span>
        </>
      )}
    </div>
  );
}

/** An approval whose words are not for the reader, who may not decide it
 *  either: that it waits, and for whom. */
function WithheldApprovalPane({ approval }: { approval: Approval }) {
  const t = useT();
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="min-h-0 flex-1 overflow-y-auto px-6 pb-8 pt-5">
        <ApprovalAsker approval={approval} />
        <ContentWithheld className="mt-2" />
      </div>
      <footer className="flex shrink-0 items-center border-t border-border bg-panel px-6 py-3">
        <p className="text-xs text-muted-foreground">
          {t("Waiting for an approver.", "Wartet auf eine Freigabe.")}
        </p>
      </footer>
    </div>
  );
}

export function ApprovalPane({
  approval,
  mayAct,
  viewOnlyBecause,
  busy,
  onDecide,
}: {
  approval: Approval;
  mayAct: boolean;
  viewOnlyBecause: ViewOnlyBecause;
  busy: boolean;
  onDecide: (
    a: Approval,
    decision: "approve" | "reject",
    reason: string,
    option: string | null,
    alwaysAllow?: boolean,
  ) => void;
}) {
  const t = useT();
  const options = approval.options ?? [];
  const [choice, setChoice] = useState<string | null>(
    approval.recommendation ?? (options.length === 1 ? options[0].key : null),
  );
  const [reason, setReason] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [always, setAlways] = useState(false);
  // A held web call the person may always allow for this one host (or for web
  // search), or a held write that becomes a rule on the agent: the server
  // says so, and names the scope.
  // The rule the card's approvals suggest (editors only; the server
  // decides) takes the place of "Immer erlauben" for this action.
  const { suggestion, keep } = useKeptSuggestion(approval.ruleSuggestion);
  const alwaysChoice =
    approval.alwaysAllowOffered && !suggestion ? alwaysAllowChoice(approval, t) : null;
  const alwaysLabel = alwaysChoice?.label ?? null;

  const toolArguments = Object.entries(approval.toolArguments ?? {});
  // Truthiness, not `!= null`: `amount_text` is a free-text column and an empty
  // string is not an amount. Testing for null alone would render a big blank
  // where the number goes AND put a confirm dialog in front of an approval that
  // has no number on it at all.
  const hasAmount = !!approval.amount;
  // Decided without what is a member's own, which is told to nobody else.
  const own = !!approval.ownWithheld;
  const needsConfirm = hasAmount || own || approval.actionType === "tool_send";
  // Its options are among what is withheld: a yes would pick none of them.
  const onlyReject = own && approval.actionType === "decision";
  const withheldText = useApprovalWithheldText();
  const canReject = reason.trim().length > 0;

  const approve = () => onDecide(approval, "approve", reason, choice, always && !!alwaysLabel);
  const reasonSentence = formatReasonContext(approval.reasonContext, t);

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="min-h-0 flex-1 space-y-6 overflow-y-auto px-6 pb-8 pt-5">
        <section>
          <ApprovalAsker approval={approval} />
          {own ? (
            <ContentWithheld own className="mt-2" />
          ) : (
            <>
              <h2 className="mt-2 font-serif text-2xl leading-tight">{approval.title}</h2>
              <div className="mt-2">
                <DiscussWithCopilot kind="approval" id={approval.id} label={approval.title} />
              </div>
            </>
          )}
          {onlyReject && (
            <p className="mt-2 text-sm text-muted-foreground">
              {t(
                "The choice is between things you cannot see. You can only reject it, and say why.",
                "Zur Auswahl steht etwas, das du nicht siehst. Du kannst nur ablehnen und sagen, warum.",
              )}
            </p>
          )}
          {reasonSentence ? (
            <div className="mt-2 flex items-start gap-2 rounded-md border border-border bg-panel/60 px-3 py-2 text-sm leading-relaxed text-foreground/90">
              <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-primary" aria-hidden />
              <span>{reasonSentence}</span>
            </div>
          ) : (
            approval.detail && (
              <p className="mt-2 text-sm leading-relaxed text-foreground/90">{approval.detail}</p>
            )
          )}
          {approval.directAccess && (
            <p className="mt-2 text-xs text-muted-foreground">
              {t("Oscar on behalf of", "Oscar im Auftrag von")} {approval.directAccess.memberName}
              {approval.directAccess.account === "own"
                ? ` · ${t("their own login", "eigenes Login")}`
                : approval.directAccess.account === "organisation"
                  ? ` · ${t("organisation account", "Organisationskonto")}`
                  : ""}
            </p>
          )}
          {isHttpUrl(approval.recordUrl) && (
            <RecordLink href={approval.recordUrl}>
              <ExternalLink className="h-3.5 w-3.5 shrink-0" aria-hidden />
              {t("Open the record", "Datensatz öffnen")}
            </RecordLink>
          )}
          {approval.relatedLinks
            ?.filter((link) => isHttpUrl(link.url))
            .map((link) => (
              <RecordLink key={link.url} href={link.url}>
                ↗ {link.label}
              </RecordLink>
            ))}
          {isHttpUrl(approval.resultUrl) && (
            <RecordLink href={approval.resultUrl}>
              <ExternalLink className="h-3.5 w-3.5 shrink-0" aria-hidden />
              {t("Created record", "Angelegter Datensatz")}
            </RecordLink>
          )}
        </section>
        {approval.actionType === "copilot.agent_builder" && approval.proposalId && (
          <section>
            <AgentBuilderCard
              proposalId={approval.proposalId}
              readOnly
              heading={t("What happens if you agree", "Was passiert, wenn du zustimmst")}
            />
          </section>
        )}

        {(approval.toolName || options.length > 0) && (
          <section>
            <div className="mb-2 text-micro">
              {t("What happens if you agree", "Was passiert, wenn du zustimmst")}
            </div>

            {approval.toolName && (
              <div className="rounded-md border border-border bg-panel/60">
                <div className="flex items-center gap-2 border-b border-border px-3 py-2">
                  <Send className="h-3.5 w-3.5 shrink-0 text-primary" />
                  <code className="truncate font-mono text-sm">{approval.toolName}</code>
                </div>
                {toolArguments.length > 0 ? (
                  <dl className="divide-y divide-border/60">
                    {toolArguments.map(([k, v]) => (
                      <div
                        key={k}
                        className="grid grid-cols-1 gap-0.5 px-3 py-2 sm:grid-cols-[minmax(0,10rem)_1fr] sm:gap-3"
                      >
                        <dt className="text-[10px] uppercase tracking-widest text-muted-foreground sm:pt-0.5">
                          {k}
                        </dt>
                        <dd className="min-w-0 font-mono text-xs">
                          <ArgumentValue value={v} />
                        </dd>
                      </div>
                    ))}
                  </dl>
                ) : (
                  <div className="px-3 py-2 text-xs text-muted-foreground">
                    {t("Called with no arguments.", "Wird ohne Argumente aufgerufen.")}
                  </div>
                )}
              </div>
            )}
            <HeldFilePreview approval={approval} />

            {options.length > 0 && (
              <div className={cn("space-y-2", approval.toolName && "mt-3")}>
                {options.map((o) => {
                  const active = o.key === choice;
                  return (
                    <button
                      key={o.key}
                      type="button"
                      onClick={() => setChoice(o.key)}
                      className={cn(
                        "flex w-full items-start gap-3 rounded-md border px-3 py-2.5 text-left transition",
                        active
                          ? "border-primary/60 bg-primary/5"
                          : "border-border hover:bg-muted/30",
                      )}
                    >
                      <span
                        className={cn(
                          "mt-1 h-3 w-3 shrink-0 rounded-full border",
                          active ? "border-primary bg-primary" : "border-muted-foreground/50",
                        )}
                      />
                      <span className="min-w-0 flex-1">
                        <span className="flex items-center gap-2 text-sm font-medium">
                          {o.label}
                          {o.key === approval.recommendation && (
                            <span className="rounded-full border border-border px-1.5 py-0.5 text-[10px] font-normal text-muted-foreground">
                              {t("agent's suggestion", "Vorschlag des Agenten")}
                            </span>
                          )}
                        </span>
                        {o.detail && (
                          <span className="mt-0.5 block text-xs text-muted-foreground">
                            {o.detail}
                          </span>
                        )}
                      </span>
                    </button>
                  );
                })}
              </div>
            )}
          </section>
        )}

        {hasAmount && (
          <section>
            <div className="text-[10px] uppercase tracking-widest text-muted-foreground">
              {t("Amount", "Betrag")}
            </div>
            <div className="mt-1 font-mono text-3xl tabular-nums">{approval.amount}</div>
          </section>
        )}

        {mayAct && (
          <section>
            <label
              htmlFor="dashboard-approval-reason"
              className="mb-2 block text-[10px] uppercase tracking-widest text-muted-foreground"
            >
              {t("Reason", "Begründung")}
              <span className="ml-1 normal-case tracking-normal text-muted-foreground/80">
                {t("— required to reject", "— zum Ablehnen erforderlich")}
              </span>
            </label>
            <textarea
              id="dashboard-approval-reason"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              rows={3}
              placeholder={t(
                "e.g. discount too high for this customer",
                "z. B. Rabatt für diesen Kunden zu hoch",
              )}
              aria-describedby={approval.commentEndsAccount ? "dashboard-approval-note" : undefined}
              className="w-full resize-none rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50"
            />
            {approval.commentEndsAccount && (
              <p id="dashboard-approval-note" className="mt-1 text-xs text-muted-foreground">
                {approval.commentEndsAccount === "any"
                  ? t(
                      "If you write something here, the work goes on without the account of the person it is for.",
                      "Schreibst du hier etwas, geht es ohne das Konto der Person weiter, für die gearbeitet wird.",
                    )
                  : t(
                      "If you reject, the work goes on without the account of the person it is for.",
                      "Lehnst du ab, geht es ohne das Konto der Person weiter, für die gearbeitet wird.",
                    )}
              </p>
            )}
          </section>
        )}
      </div>

      <footer className="flex shrink-0 flex-wrap items-center gap-2 border-t border-border bg-panel px-6 py-3">
        {!mayAct ? (
          <p className="text-xs text-muted-foreground">
            {viewOnlyBecause === "role"
              ? t(
                  "You can read every department, but decide in none — your role is read-only.",
                  "Du kannst alle Abteilungen einsehen, aber in keiner entscheiden — deine Rolle ist nur lesend.",
                )
              : t(
                  "You can read this one, but not decide it — your seat in this department is view-only.",
                  "Du kannst diesen Vorgang einsehen, aber nicht entscheiden — dein Platz in dieser Abteilung ist nur lesend.",
                )}
          </p>
        ) : (
          <>
            <button
              type="button"
              onClick={() => onDecide(approval, "reject", reason, null)}
              disabled={busy || !canReject}
              title={
                canReject
                  ? undefined
                  : t(
                      "Give a reason first — a rejection with none is a dead end for the agent that has to act on it",
                      "Bitte zuerst begründen — eine Ablehnung ohne Begründung ist eine Sackgasse für den Agenten, der damit weiterarbeiten muss",
                    )
              }
              className="inline-flex items-center gap-1.5 rounded-md border border-[color:var(--status-error)]/40 bg-[color:var(--status-error)]/10 px-3 py-2 text-sm text-[color:var(--status-error)] transition hover:brightness-110 disabled:opacity-40"
            >
              <XCircle className="h-4 w-4" /> {t("Reject", "Ablehnen")}
            </button>
            {alwaysLabel && (
              <button
                type="button"
                aria-pressed={always}
                title={alwaysChoice?.help}
                onClick={() => setAlways((v) => !v)}
                disabled={busy}
                className={`inline-flex items-center gap-1.5 rounded-md border px-3 py-2 text-sm transition disabled:opacity-40 ${
                  always
                    ? "border-primary bg-primary/10 text-foreground"
                    : "border-border text-muted-foreground hover:text-foreground"
                }`}
              >
                {alwaysLabel}
              </button>
            )}
            {!onlyReject && (
              <button
                type="button"
                onClick={() => (needsConfirm ? setConfirming(true) : approve())}
                disabled={busy}
                className="ml-auto inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition hover:brightness-110 glow-teal disabled:opacity-50"
              >
                <Check className="h-4 w-4" /> {t("Approve", "Zustimmen")}
              </button>
            )}
          </>
        )}
        {suggestion && approval.agentId && (
          <ApprovalRuleSuggestion
            agentId={approval.agentId}
            suggestion={suggestion}
            onEngage={keep}
            className="basis-full"
          />
        )}
      </footer>

      <AlertDialog open={confirming} onOpenChange={setConfirming}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("Approve this?", "Wirklich zustimmen?")}</AlertDialogTitle>
            <AlertDialogDescription>
              {own
                ? withheldText(approval)
                : hasAmount
                  ? t(
                      `Approving releases ${approval.amount}. The agent carries on immediately and this cannot be taken back.`,
                      `Mit der Zustimmung werden ${approval.amount} freigegeben. Der Agent macht sofort weiter, und das lässt sich nicht zurücknehmen.`,
                    )
                  : t(
                      `Approving lets the agent run ${approval.toolName ?? "this action"} now. It sends something outward and cannot be taken back.`,
                      `Mit der Zustimmung führt der Agent ${approval.toolName ?? "diese Aktion"} sofort aus. Dabei geht etwas nach außen, und das lässt sich nicht zurücknehmen.`,
                    )}
  seated,
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("Cancel", "Abbrechen")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
  /** They answer for the department, though maybe not this one. */
  seated: boolean;
                setConfirming(false);
                approve();
              }}
            >
              {t("Yes, approve", "Ja, zustimmen")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}

function ArgumentValue({ value }: { value: unknown }) {
  if (value === null || value === undefined)
    return <span className="text-muted-foreground">—</span>;
  if (typeof value === "object") {
    return (
      <pre className="overflow-x-auto whitespace-pre-wrap break-words text-xs leading-relaxed">
        {JSON.stringify(value, null, 2)}
      </pre>
    );
  }
  return <span className="break-words">{String(value)}</span>;
}

function ClarificationPane({
  clarification,
  mayAct,
  viewOnlyBecause,
  busy,
  onAnswer,
}: {
  clarification: Clarification;
  mayAct: boolean;
  viewOnlyBecause: ViewOnlyBecause;
  busy: boolean;
  onAnswer: (c: Clarification, answer: { text?: string; answers?: QuestionAnswers }) => void;
}) {
  const t = useT();
  const [text, setText] = useState("");
  // `{question id: picked option keys}` and `{question id: own words}`, exactly
  // as the chat's question card keeps them. The inbox sends `answers` when the
  // run parked on structured questions: on SEVERAL questions free prose would
  // collapse onto the first one, which is the 422 that locked people out.
  const [picked, setPicked] = useState<Record<string, string[]>>({});
  const [free, setFree] = useState<Record<string, string>>({});
  const questions = clarification.questions ?? [];
  const other = "__other__";

  function collect(): QuestionAnswers {
    const out: QuestionAnswers = {};
    for (const q of questions) {
      const keys = picked[q.id] ?? [];
      const own = (free[q.id] ?? "").trim();
      if (q.kind === "text") {
        if (own) out[q.id] = own;
      } else if (keys.includes(other) && own) {
        out[q.id] = own;
      } else {
        const options = keys.filter((k) => k !== other);
        if (options.length > 0) out[q.id] = options;
      }
    }
    return out;
  }

  // Own words in somebody else's run take their account away from it (the
  // server's `wordsEndAccount`); an offered option does not, so the line comes
  // with a field to write in.
  const ownWordsNoteId = "dashboard-clarification-note";
  const writes =
    questions.length === 0 ||
    questions.some((q) => q.kind === "text" || (picked[q.id] ?? []).includes(other));
  const ownWordsNote = clarification.wordsEndAccount && writes && (
    <p id={ownWordsNoteId} className="mt-1 text-xs text-muted-foreground">
      {t(
        "If you answer in your own words, the run goes on without the account of the person it works for.",
        "Antwortest du in eigenen Worten, läuft der Lauf ohne das Konto der Person weiter, für die er arbeitet.",
      )}
    </p>
  );

  const chosen = Object.keys(collect()).length;
  const canSend = questions.length > 0 ? chosen === questions.length : text.trim().length > 0;

  function toggle(q: QuestionDTO, key: string) {
    const current = picked[q.id] ?? [];
    let next: string[];
    if (q.kind !== "multi") next = [key];
    else if (current.includes(key)) next = current.filter((k) => k !== key);
    else if (key === other) next = [other];
    else next = [...current.filter((k) => k !== other), key];
    if (q.kind === "multi" && current.includes(other) && !next.includes(other)) {
      setFree((p) => ({ ...p, [q.id]: "" }));
    }
    setPicked((prev) => ({ ...prev, [q.id]: next }));
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="min-h-0 flex-1 space-y-6 overflow-y-auto px-6 pb-8 pt-5">
        <section>
          <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
            <AgentAvatar seed={clarification.agentId} size={20} ariaHidden />
            <span className="font-medium text-foreground">
              {clarification.agentName || clarification.agentId}
            </span>
            {clarification.departmentName && (
              <>
                <ArrowRight className="h-3 w-3" />
                <span>{clarification.departmentName}</span>
              </>
            )}
          </div>
          {clarification.contentHidden ? (
            <ContentWithheld className="mt-2" />
          ) : (
            <>
              <div className="mt-2 text-[10px] uppercase tracking-widest text-muted-foreground">
                {t("Waiting on your answer", "Wartet auf deine Antwort")}
              </div>
              <p className="mt-1 text-sm text-foreground/90">{clarification.question}</p>
            </>
          )}
        </section>

        {mayAct && questions.length > 0 && (
          <section className="space-y-4">
            {questions.map((q) => {
              const chosenKeys = picked[q.id] ?? [];
              return (
                <div key={q.id} className="space-y-2">
                  <div className="text-xs font-medium text-foreground">
                    {q.prompt}
                    {q.required && <span className="ml-1 text-muted-foreground">*</span>}
                  </div>
                  <div className="flex flex-col gap-1.5">
                    {q.options.map((o) => {
                      const on = chosenKeys.includes(o.key);
                      return (
                        <button
                          key={o.key}
                          type="button"
                          onClick={() => toggle(q, o.key)}
                          className={cn(
                            "rounded-md border border-border px-3 py-2 text-left text-sm transition hover:border-primary/50",
                            on && "border-primary/60 bg-primary/10",
                          )}
                        >
                          <span className="font-medium">{o.label}</span>
                          {o.detail && (
                            <span className="block text-xs text-muted-foreground">{o.detail}</span>
                          )}
                        </button>
                      );
                    })}
                    {q.allowOther && (
                      <button
                        type="button"
                        onClick={() => toggle(q, other)}
                        className={cn(
                          "rounded-md border border-border px-3 py-2 text-left text-sm transition hover:border-primary/50",
                          chosenKeys.includes(other) && "border-primary/60 bg-primary/10",
                        )}
                      >
                        {t("Other answer", "Andere Antwort")}
                      </button>
                    )}
                  </div>
                  {(q.kind === "text" || chosenKeys.includes(other)) && (
                    <input
                      aria-label={q.prompt}
                      aria-describedby={ownWordsNote ? ownWordsNoteId : undefined}
                      maxLength={2000}
                      value={free[q.id] ?? ""}
                      onChange={(e) => setFree((p) => ({ ...p, [q.id]: e.target.value }))}
                      className="h-9 w-full rounded-md border border-border bg-background/40 px-3 text-sm outline-none focus:border-primary/50"
                      placeholder={t("Answer in your own words", "Antworte in eigenen Worten")}
                    />
                  )}
                </div>
              );
            })}
            {ownWordsNote}
          </section>
        )}

        {mayAct && questions.length === 0 && (
          <section>
            <label
              htmlFor="dashboard-clarification-answer"
              className="mb-2 block text-[10px] uppercase tracking-widest text-muted-foreground"
            >
              {t("Your answer", "Deine Antwort")}
            </label>
            <textarea
              id="dashboard-clarification-answer"
              value={text}
              onChange={(e) => setText(e.target.value)}
              aria-describedby={ownWordsNote ? ownWordsNoteId : undefined}
              rows={4}
              placeholder={t("Answer in your own words", "Antworte in eigenen Worten")}
              className="w-full resize-none rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50"
            />
            {ownWordsNote}
          </section>
        )}
      </div>

      <footer className="flex shrink-0 items-center justify-end gap-2 border-t border-border bg-panel px-6 py-3">
        {!mayAct ? (
          <p className="mr-auto text-xs text-muted-foreground">
            {seated
              ? t(
                  "The question is waiting for somebody else.",
                  "Die Frage wartet auf jemand anderen.",
                )
              : clarification.contentHidden
                ? t(
                    "Whoever may decide in this department answers the question.",
                    "Die Frage beantwortet, wer in dieser Abteilung entscheiden darf.",
                  )
                : viewOnlyBecause === "role"
                  ? t(
                      "You can read every department's questions, but answer none — your role is read-only.",
                      "Du kannst die Fragen aller Abteilungen lesen, aber keine beantworten — deine Rolle ist nur lesend.",
                    )
                  : t(
                      "You can read this question, but not answer it — your seat in this department is view-only.",
                      "Du kannst diese Frage lesen, aber nicht beantworten — dein Platz in dieser Abteilung ist nur lesend.",
                    )}
          </p>
        ) : (
          <button
            type="button"
            onClick={() =>
              questions.length > 0
                ? onAnswer(clarification, { answers: collect() })
                : onAnswer(clarification, { text })
            }
            disabled={busy || !canSend}
            className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition hover:brightness-110 glow-teal disabled:opacity-40"
          >
            <Check className="h-4 w-4" /> {t("Answer", "Antworten")}
          </button>
        )}
      </footer>
    </div>
  );
}

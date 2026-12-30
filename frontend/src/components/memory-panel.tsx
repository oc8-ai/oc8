import { useId, useState, type ReactNode } from "react";
import { Link } from "@tanstack/react-router";
import {
  BookOpen,
  Check,
  ChevronDown,
  ChevronRight,
  Pencil,
  RotateCcw,
  Trash2,
  X,
} from "lucide-react";
import { Panel } from "@/components/app-shell";
import { ApiError } from "@/lib/api";
import { useT } from "@/lib/i18n";
import { givenTitle } from "@/lib/note-title";
import { cn } from "@/lib/utils";

/** What the panel needs of a note: an agent's `MemoryRecord` and a member's
 *  `CopilotNoteDTO` both fit. The learning fields are absent on older servers
 *  and read as "noted by the agent, live, approved". */
export interface MemoryItem {
  id: string;
  content: string;
  createdAt: string;
  status?: string;
  origin?: string;
  reason?: string | null;
  sourceRunId?: string | null;
  archived?: boolean;
  edited?: boolean;
  /** Of a member's note with Oscar only. */
  title?: string;
  kind?: "always" | "lookup";
  expiresAt?: string | null;
  lastDay?: string | null;
  onlyWhenNeeded?: boolean;
  /** It may hold restricted content: only a run on a local model is given it. */
  localModelOnly?: boolean;
  /** Its text is kept back while an administrator blocks the system it is from. */
  hidden?: string | null;
}

export interface MemoryPanelProps {
  records: MemoryItem[] | undefined;
  isLoading: boolean;
  /** May change this memory: without it the notes are only shown. */
  mayManage: boolean;
  onDelete: (recordId: string) => void;
  /** Rewords a note; a rejection is shown under the editor. */
  onEdit?: (recordId: string, content: string) => Promise<unknown>;
  /** An editor of its own in place of the plain rewording. */
  renderEditor?: (recordId: string, close: () => void) => ReactNode;
  onRestore?: (recordId: string) => void;
  onAccept?: (recordId: string) => void;
  onReject?: (recordId: string) => void;
  /** The note an action is running on: its buttons wait. */
  busyId: string | null;
  emptyLabel: string;
  /** The agent whose runs a lesson's "aus diesem Lauf" links into. */
  runAgentId?: string;
  /** Without the panel frame, for a narrow side panel (the Copilot's notes). */
  bare?: boolean;
}

/** The memory tiers' shared list -- the agent page's Memory tab and the
 * member's own Copilot notes are the same UI over a different hook, so this
 * takes plain data + callbacks rather than fetching itself.
 *
 * Sections: "Vorschläge" (proposed lessons waiting for a person; first, and
 * only when there are any), the live notes, each marked with where it came
 * from, and a collapsed "Archiviert" with what no run recalls any more. */
export function MemoryPanel(props: MemoryPanelProps) {
  const t = useT();
  const { records, isLoading, bare, emptyLabel } = props;
  const Frame = bare ? BareFrame : Panel;
  const proposalsId = useId();

  if (isLoading) {
    return (
      <Frame className="p-10 text-center text-sm text-muted-foreground">
        {t("Loading…", "Wird geladen…")}
      </Frame>
    );
  }

  if (!records || records.length === 0) {
    return (
      <Frame className={bare ? "py-4 text-center" : "p-10 text-center"}>
        <BookOpen className="mx-auto mb-3 h-6 w-6 text-muted-foreground/60" />
        <p className="text-sm text-muted-foreground">{emptyLabel}</p>
      </Frame>
    );
  }

  const proposals = records.filter((r) => r.status === "pending");
  const archived = records.filter((r) => r.status !== "pending" && r.archived);
  const active = records.filter((r) => r.status !== "pending" && !r.archived);

  return (
    <Frame className={bare ? "space-y-4" : "space-y-5 p-5"}>
      {proposals.length > 0 && (
        <section aria-labelledby={proposalsId}>
          <h4
            id={proposalsId}
            className="mb-1 text-xs uppercase tracking-wider text-muted-foreground"
          >
            {t("Proposals", "Vorschläge")}
          </h4>
          <p className="mb-2 text-xs text-muted-foreground">
            {t(
              "Lessons about approvals, checks or limits only take effect once you accept them.",
              "Lehren zu Freigaben, Prüfungen oder Grenzen wirken erst, wenn du sie übernimmst.",
            )}
          </p>
          <ul className="space-y-2">
            {proposals.map((r) => (
              <MemoryRow {...props} key={r.id} record={r} kind="proposal" />
            ))}
          </ul>
        </section>
      )}

      {active.length > 0 && (
        <section>
          <div className="mb-3 text-xs uppercase tracking-wider text-muted-foreground">
            {active.length} {t("memories", "Erinnerungen")}
          </div>
          <ul className="space-y-2">
            {active.map((r) => (
              <MemoryRow {...props} key={r.id} record={r} kind="active" />
            ))}
          </ul>
        </section>
      )}

      {archived.length > 0 && <ArchivedSection {...props} records={archived} />}
    </Frame>
  );
}

function BareFrame({ className, children }: { className?: string; children: ReactNode }) {
  return <div className={className}>{children}</div>;
}

function ArchivedSection({ records, ...props }: MemoryPanelProps & { records: MemoryItem[] }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const Chevron = open ? ChevronDown : ChevronRight;
  return (
    <section>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex items-center gap-1 text-xs uppercase tracking-wider text-muted-foreground hover:text-foreground"
      >
        <Chevron className="h-3.5 w-3.5" aria-hidden />
        {t("Archived", "Archiviert")} ({records.length})
      </button>
      {open && (
        <>
          <p className="mt-1 text-xs text-muted-foreground">
            {t(
              "No run recalls these any more. Restore one to use it again.",
              "Diese ruft kein Lauf mehr ab. Stell eine wieder her, um sie wieder zu nutzen.",
            )}
          </p>
          <ul className="mt-2 space-y-2">
            {records.map((r) => (
              <MemoryRow {...props} key={r.id} record={r} kind="archived" />
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

function OriginBadge({ origin }: { origin: string | undefined }) {
  const t = useT();
  const [label, tone] =
    origin === "learned"
      ? [t("Learned", "Gelernt"), "bg-primary/15 text-primary"]
      : origin === "manual"
        ? [t("Manual", "Manuell"), "bg-muted text-foreground/80"]
        : [t("By the agent", "Vom Agenten"), "bg-muted text-muted-foreground"];
  return <span className={cn("rounded px-1.5 py-0.5 text-[10px] font-medium", tone)}>{label}</span>;
}

/** Until when a note holds, by its last day. */
function Expiry({ at, lastDay }: { at: string; lastDay: string }) {
  const t = useT();
  const day = new Date(`${lastDay}T00:00`).toLocaleDateString();
  if (new Date(at).getTime() > Date.now()) return <span>{t(`Until ${day}`, `Bis ${day}`)}</span>;
  return (
    <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-foreground/80">
      {t(`Expired ${day}, no longer used`, `Abgelaufen ${day}, wird nicht mehr genutzt`)}
    </span>
  );
}

/** A rejected rewording, in words: a lesson worded too long names its limit. */
function editError(t: ReturnType<typeof useT>, error: unknown): string {
  if (error instanceof ApiError && error.status === 422) {
    const limit = /at most (\d+) characters/.exec(error.message)?.[1];
    if (limit) {
      return t(
        `A lesson is at most ${limit} characters.`,
        `Eine Lehre hat höchstens ${limit} Zeichen.`,
      );
    }
    return error.message;
  }
  if (error instanceof ApiError && error.status === 409) return error.message;
  return t("Couldn't save the change.", "Die Änderung konnte nicht gespeichert werden.");
}

const ICON_BUTTON =
  "shrink-0 rounded-md p-1.5 text-muted-foreground transition hover:bg-muted hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50";
const TEXT_BUTTON =
  "inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-xs transition hover:bg-muted disabled:cursor-not-allowed disabled:opacity-50";

function MemoryRow({
  record: r,
  kind,
  mayManage,
  onDelete,
  onEdit,
  renderEditor,
  onRestore,
  onAccept,
  onReject,
  busyId,
  runAgentId,
}: Omit<MemoryPanelProps, "records"> & {
  record: MemoryItem;
  kind: "proposal" | "active" | "archived";
}) {
  const t = useT();
  const [draft, setDraft] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const busy = busyId === r.id || saving;
  const editing = draft !== null;
  const title = givenTitle(r);

  async function save() {
    if (!onEdit || draft === null) return;
    const content = draft.trim();
    if (!content || content === r.content) {
      setDraft(null);
      setError(null);
      return;
    }
    setSaving(true);
    setError(null);
    try {
      await onEdit(r.id, content);
      setDraft(null);
    } catch (e) {
      setError(editError(t, e));
    } finally {
      setSaving(false);
    }
  }

  return (
    <li
      className={cn(
        "rounded-md border bg-background/30 p-3 text-sm",
        kind === "proposal" ? "border-primary/40" : "border-border/60",
        kind === "archived" && "opacity-75",
      )}
    >
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          {editing && renderEditor ? (
            renderEditor(r.id, () => setDraft(null))
          ) : editing ? (
            <textarea
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              rows={3}
              aria-label={t("Memory", "Erinnerung")}
              className="w-full rounded-md border border-border bg-background/30 p-2 text-sm text-foreground"
            />
          ) : r.hidden ? (
            <p className="italic text-muted-foreground">
              {t(
                "Hidden: this note is from a system your administrators have blocked for personal logins. It comes back when the block ends.",
                "Ausgeblendet: Diese Notiz stammt aus einem System, das die Administration für persönliche Zugänge gesperrt hat. Sie ist wieder da, wenn die Sperre endet.",
              )}
            </p>
          ) : (
            <>
              {title && <p className="font-medium">{title}</p>}
              <p className="whitespace-pre-wrap text-foreground/90">{r.content}</p>
            </>
          )}
        </div>
        {mayManage && !editing && (
          <div className="flex shrink-0 items-center gap-0.5">
            {kind === "proposal" && onAccept && !r.hidden && (
              <button
                type="button"
                onClick={() => onAccept(r.id)}
                disabled={busy}
                className={cn(TEXT_BUTTON, "border-primary/50 text-primary")}
              >
                <Check className="h-3.5 w-3.5" aria-hidden />
                {t("Accept", "Übernehmen")}
              </button>
            )}
            {kind === "proposal" && onReject && (
              <button
                type="button"
                onClick={() => onReject(r.id)}
                disabled={busy}
                className={TEXT_BUTTON}
              >
                <X className="h-3.5 w-3.5" aria-hidden />
                {t("Discard", "Verwerfen")}
              </button>
            )}
            {kind === "archived" && onRestore && !r.hidden && (
              <button
                type="button"
                onClick={() => onRestore(r.id)}
                disabled={busy}
                className={TEXT_BUTTON}
              >
                <RotateCcw className="h-3.5 w-3.5" aria-hidden />
                {t("Restore", "Wiederherstellen")}
              </button>
            )}
            {(onEdit || renderEditor) && kind !== "archived" && !r.hidden && (
              <button
                type="button"
                onClick={() => {
                  setDraft(r.content);
                  setError(null);
                }}
                disabled={busy}
                aria-label={t("Edit", "Bearbeiten")}
                title={t("Edit this memory", "Diese Erinnerung bearbeiten")}
                className={ICON_BUTTON}
              >
                <Pencil className="h-3.5 w-3.5" />
              </button>
            )}
            {kind !== "proposal" && (
              <button
                type="button"
                onClick={() => onDelete(r.id)}
                disabled={busy}
                aria-label={t("Delete", "Löschen")}
                title={t("Delete this memory", "Diese Erinnerung löschen")}
                className={cn(
                  ICON_BUTTON,
                  "hover:bg-[color:var(--status-error)]/10 hover:text-[color:var(--status-error)]",
                )}
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        )}
      </div>

      {editing && !renderEditor && (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => void save()}
            disabled={saving || !draft?.trim()}
            className="rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground disabled:opacity-40"
          >
            {t("Save", "Speichern")}
          </button>
          <button
            type="button"
            onClick={() => {
              setDraft(null);
              setError(null);
            }}
            disabled={saving}
            className={TEXT_BUTTON}
          >
            {t("Cancel", "Abbrechen")}
          </button>
          {error && (
            <span role="alert" className="text-xs text-[color:var(--status-error)]">
              {error}
            </span>
          )}
        </div>
      )}

      {r.origin === "learned" && (r.reason || r.sourceRunId) && (
        <p className="mt-2 text-xs text-muted-foreground">
          {r.reason && (
            <>
              {t("Why:", "Warum:")} {r.reason}
            </>
          )}
          {r.reason && r.sourceRunId && runAgentId && " · "}
          {r.sourceRunId && runAgentId && (
            <Link
              to="/agents/$id"
              params={{ id: runAgentId }}
              search={{ tab: "livelog", runId: r.sourceRunId }}
              className="text-primary hover:underline"
            >
              {t("from this run", "aus diesem Lauf")}
            </Link>
          )}
        </p>
      )}

      {r.onlyWhenNeeded && !r.hidden && (
        <p className="mt-2 text-xs text-muted-foreground">
          {t(
            "Oscar reads this only when it is needed, because it comes from protected knowledge.",
            "Oscar liest das nur, wenn es gebraucht wird, weil es aus geschütztem Wissen stammt.",
          )}
        </p>
      )}

      {r.localModelOnly && !r.hidden && (
        <p className="mt-2 text-xs text-muted-foreground">
          {t(
            "Only used with a local model, because it may hold restricted content.",
            "Wird nur mit einem lokalen Modell genutzt, weil eingeschränkte Inhalte darin sein können.",
          )}
        </p>
      )}

      <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
        <OriginBadge origin={r.origin} />
        {r.kind === "always" && !r.onlyWhenNeeded && !r.localModelOnly && !r.hidden && (
          <span className="rounded bg-primary/15 px-1.5 py-0.5 text-[10px] font-medium text-primary">
            {t("Always present", "Immer dabei")}
          </span>
        )}
        {r.expiresAt && r.lastDay && <Expiry at={r.expiresAt} lastDay={r.lastDay} />}
        <span>{new Date(r.createdAt).toLocaleString()}</span>
        {r.edited && <span>· {t("edited", "bearbeitet")}</span>}
      </div>
    </li>
  );
}

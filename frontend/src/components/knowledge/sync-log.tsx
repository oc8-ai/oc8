// The run log ("Logs" / "Protokoll") of a data source or a knowledge base:
// every sync and access sweep, newest first, styled like the agent activity
// feed -- when it ran, what started it (the schedule or a person), its status
// in the feed's colours, how long it took and what it counted. A failed run
// shows its error, a partial one its warning. The header says when the
// schedule fires next.
import { Panel } from "@/components/app-shell";
import { formatMs } from "@/lib/format";
import { useT } from "@/lib/i18n";
import {
  useSyncRuns,
  type SyncRun,
  type SyncRunPage,
  type SyncRunScope,
} from "@/lib/knowledge-connector-hooks";

export function SyncLog({ scope }: { scope: SyncRunScope }) {
  const t = useT();
  const runs = useSyncRuns(scope);
  if (!runs.data) {
    return (
      <SyncLogFrame>
        <p className="py-4 text-center text-xs text-muted-foreground">
          {runs.isError
            ? t("Could not load the runs.", "Die Läufe konnten nicht geladen werden.")
            : t("Loading…", "Wird geladen …")}
        </p>
      </SyncLogFrame>
    );
  }
  return (
    <SyncLogView
      page={runs.data}
      showSource={"kbId" in scope}
      onLoadMore={runs.hasMore ? () => void runs.loadMore() : undefined}
      loading={runs.isFetching}
    />
  );
}

function SyncLogFrame({ children }: { children: React.ReactNode }) {
  const t = useT();
  return (
    <section>
      <h3 className="mb-2 text-xs uppercase tracking-widest text-muted-foreground">
        {t("Logs", "Protokoll")}
      </h3>
      {children}
    </section>
  );
}

export function SyncLogView({
  page,
  showSource = false,
  onLoadMore,
  loading = false,
}: {
  page: SyncRunPage;
  // On a base's log: name the source a run came from, not the base.
  showSource?: boolean;
  onLoadMore?: () => void;
  loading?: boolean;
}) {
  const t = useT();
  const more = onLoadMore && page.items.length < page.totalCount;
  return (
    <SyncLogFrame>
      <Panel className="p-4">
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
          <span>
            {page.nextRunAt
              ? t("Next scheduled run:", "Nächster geplanter Lauf:") +
                " " +
                new Date(page.nextRunAt).toLocaleString()
              : t("No schedule", "Kein Zeitplan")}
          </span>
          {page.nextAccessSweepAt && (
            <span>
              {t("Next access check:", "Nächster Rechteabgleich:") +
                " " +
                new Date(page.nextAccessSweepAt).toLocaleString()}
            </span>
          )}
          <span className="font-mono text-[10px]">{page.totalCount}</span>
        </div>
        {page.items.length === 0 ? (
          <div className="py-6 text-center text-xs text-muted-foreground">
            {t("No runs yet.", "Noch keine Läufe.")}
          </div>
        ) : (
          <>
            <ul className="divide-y divide-border">
              {page.items.map((run) => (
                <SyncRunRow key={run.id} run={run} showSource={showSource} />
              ))}
            </ul>
            {more && (
              <button
                type="button"
                onClick={onLoadMore}
                disabled={loading}
                className="mt-3 w-full rounded-md border border-border py-2 text-xs text-muted-foreground transition hover:bg-muted/40 disabled:opacity-50"
              >
                {t("Load more", "Mehr laden")}
              </button>
            )}
          </>
        )}
      </Panel>
    </SyncLogFrame>
  );
}

const STATUS_COLOR: Record<string, string> = {
  succeeded: "var(--status-running)",
  partial: "var(--status-warning)",
  failed: "var(--status-error)",
  queued: "var(--primary)",
  running: "var(--primary)",
};

function SyncRunRow({ run, showSource }: { run: SyncRun; showSource: boolean }) {
  const t = useT();
  const color = STATUS_COLOR[run.status] ?? "var(--primary)";
  const status =
    {
      succeeded: t("succeeded", "erfolgreich"),
      partial: t("partial", "teilweise"),
      failed: t("failed", "fehlgeschlagen"),
      queued: t("queued", "eingereiht"),
      running: t("running", "läuft"),
    }[run.status] ?? run.status;
  const trigger =
    run.trigger === "scheduled"
      ? t("Schedule", "Zeitplan")
      : run.trigger === "manual"
        ? t("Manual", "Manuell")
        : run.trigger === "access_sweep"
          ? t("Access turned on", "Rechte aktiviert")
          : t("Unknown", "Unbekannt");
  const target = showSource ? run.dataSourceName : run.kbName;
  const summary = countSummary(run.counts, t);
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
          {status}
        </span>
        <span className="rounded-full border border-border px-2 py-0.5 text-[10px] font-medium text-muted-foreground">
          {trigger}
        </span>
        {run.kind === "access_sweep" && (
          <span className="rounded-full border border-border px-2 py-0.5 text-[10px] font-medium text-muted-foreground">
            {t("Access check", "Rechteabgleich")}
          </span>
        )}
        {target && <span className="min-w-0 truncate text-foreground/90">{target}</span>}
        <span className="ml-auto font-mono text-xs text-muted-foreground">
          {new Date(run.createdAt).toLocaleString()}
        </span>
      </div>
      <div className="mt-1 flex flex-wrap gap-x-3 text-xs text-muted-foreground">
        {run.durationMs != null && <span>{formatMs(run.durationMs)}</span>}
        {summary && <span>{summary}</span>}
      </div>
      {run.error && (run.status === "failed" || run.status === "partial") && (
        <p
          data-tone={run.status === "failed" ? "error" : "warning"}
          className="mt-1 break-words text-xs"
          style={{
            color: run.status === "failed" ? "var(--status-error)" : "var(--status-warning)",
          }}
        >
          {run.error}
          {run.errorOmitted > 0 &&
            "… (+" + run.errorOmitted + " " + t("more characters", "weitere Zeichen") + ")"}
        </p>
      )}
    </li>
  );
}

// "3 found · 2 ingested · 5 chunks": the counters a run reports, in a fixed
// order, those at zero left out.
function countSummary(
  counts: Record<string, number>,
  t: (en: string, de?: string) => string,
): string {
  const labels: Array<[string, string]> = [
    ["fetched", t("found", "gefunden")],
    ["ingested", t("ingested", "übernommen")],
    ["unchanged", t("unchanged", "unverändert")],
    ["skipped", t("skipped", "übersprungen")],
    ["deleted", t("deleted", "gelöscht")],
    ["chunks", t("chunks", "Chunks")],
    ["deferred", t("deferred", "zurückgestellt")],
    ["suppressed", t("suppressed", "unterdrückt")],
    ["swept", t("checked", "geprüft")],
    ["errors", t("errors", "Fehler")],
  ];
  return labels
    .filter(([key]) => (counts[key] ?? 0) > 0)
    .map(([key, label]) => `${counts[key]} ${label}`)
    .join(" · ");
}

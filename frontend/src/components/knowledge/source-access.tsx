// A data source that follows the source's own permissions: the line on its
// card, the switch in its edit drawer and the hint a person gets when they
// see only what the whole organisation may. The wording names the product a
// source's connector signs in with, keyed by that provider (the connector's
// `requiresOauth`, the hint's `connectProvider`); any other provider reads
// generically. Core and the API stay product-neutral.
import { Info, ShieldCheck } from "lucide-react";
import { describeCron } from "@/lib/describe-cron";
import { fill } from "@/components/connections/texts";
import { useT } from "@/lib/i18n";
import type { AccessReport, DataSource, SourceAccessHint } from "@/lib/mock-data";

type Translate = ReturnType<typeof useT>;

interface ProviderCopy {
  /** The card line with the nightly default permission check. */
  line: (t: Translate) => string;
  /** The card line when the source has its own permission schedule. */
  scheduledLine: (t: Translate) => string;
  connect: (t: Translate) => string;
}

const PROVIDER_COPY: Record<string, ProviderCopy> = {
  microsoft: {
    line: (t) =>
      t(
        "Access follows SharePoint permissions; content changes apply within {interval}, permission changes by the next nightly check.",
        "Zugriff folgt den SharePoint-Berechtigungen; Inhaltsänderungen gelten nach {interval}, Rechteänderungen nach der nächsten nächtlichen Prüfung.",
      ),
    scheduledLine: (t) =>
      t(
        "Access follows SharePoint permissions; content changes apply within {interval}, permission changes by the next permission check ({accessInterval}).",
        "Zugriff folgt den SharePoint-Berechtigungen; Inhaltsänderungen gelten nach {interval}, Rechteänderungen nach der nächsten Rechteprüfung ({accessInterval}).",
      ),
    connect: (t) =>
      t(
        "Connect your Microsoft account to see documents shared with you.",
        "Verbinde dein Microsoft-Konto, um Dokumente zu sehen, die für dich freigegeben sind.",
      ),
  },
};

const GENERIC_COPY: ProviderCopy = {
  line: (t) =>
    t(
      "Access follows the source's permissions; content changes apply within {interval}, permission changes by the next nightly check.",
      "Zugriff folgt den Berechtigungen der Quelle; Inhaltsänderungen gelten nach {interval}, Rechteänderungen nach der nächsten nächtlichen Prüfung.",
    ),
  scheduledLine: (t) =>
    t(
      "Access follows the source's permissions; content changes apply within {interval}, permission changes by the next permission check ({accessInterval}).",
      "Zugriff folgt den Berechtigungen der Quelle; Inhaltsänderungen gelten nach {interval}, Rechteänderungen nach der nächsten Rechteprüfung ({accessInterval}).",
    ),
  connect: (t) =>
    t(
      "Connect your own account at this source to see documents shared with you.",
      "Verbinde dein eigenes Konto bei dieser Quelle, um Dokumente zu sehen, die für dich freigegeben sind.",
    ),
};

function copyFor(provider: string | null | undefined): ProviderCopy {
  return (provider && PROVIDER_COPY[provider]) || GENERIC_COPY;
}

/** How soon content changes arrive: the content schedule in words, else
 *  "manual sync". Lower-cased to sit inside a sentence. */
function syncInterval(scheduleCron: string | null | undefined, t: Translate): string {
  if (!scheduleCron) return t("manual sync", "manuellem Sync");
  const words = describeCron(scheduleCron, t);
  return words.charAt(0).toLowerCase() + words.slice(1);
}

/** The card line: the nightly copy for the default permission check, the
 *  source's own permission schedule in words when it has one. */
function accessLine(
  source: { scheduleCron?: string | null; accessScheduleCron?: string | null },
  provider: string | null | undefined,
  t: Translate,
): string {
  const copy = copyFor(provider);
  const interval = syncInterval(source.scheduleCron, t);
  if (!source.accessScheduleCron) return fill(copy.line(t), { interval });
  const words = describeCron(source.accessScheduleCron, t);
  return fill(copy.scheduledLine(t), {
    interval,
    accessInterval: words.charAt(0).toLowerCase() + words.slice(1),
  });
}

function hiddenReasonLabel(reason: string, t: Translate): string {
  switch (reason) {
    case "site_group":
      return t("classic site group", "klassische Websitegruppe");
    case "site_user_without_id":
      return t("site user without directory id", "Websitebenutzer ohne Verzeichnis-ID");
    case "permission_read_failed":
      return t("permissions unreadable", "Berechtigungen nicht lesbar");
    case "access_missing":
      return t("no permissions delivered", "keine Berechtigungen geliefert");
    default:
      return t("other", "Sonstiges");
  }
}

function sweepStatusLabel(status: string, t: Translate): string {
  switch (status) {
    case "queued":
      return t("queued", "eingereiht");
    case "running":
      return t("running", "läuft");
    case "succeeded":
      return t("ok", "ok");
    case "failed":
      return t("failed", "fehlgeschlagen");
    default:
      return status;
  }
}

/** The card's access block for a source that follows the source's permissions:
 *  the verbatim line, what the stored lists come to and the last access check. */
export function SourceAccessSummary({
  source,
  provider,
}: {
  source: Pick<
    DataSource,
    | "followSourceAccess"
    | "scheduleCron"
    | "accessScheduleCron"
    | "accessReport"
    | "lastAccessSweepAt"
    | "lastAccessSweepStatus"
  >;
  provider?: string | null;
}) {
  const t = useT();
  if (!source.followSourceAccess) return null;
  const report = source.accessReport;
  return (
    <div
      data-testid="source-access-summary"
      className="mt-3 space-y-1.5 rounded-md border border-border bg-background/40 px-2.5 py-2 text-xs text-muted-foreground"
    >
      <p className="flex gap-1.5 text-foreground">
        <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0 text-primary" />
        <span>{accessLine(source, provider, t)}</span>
      </p>
      {report && (
        <p>
          {fill(
            t(
              "{withAccess} documents with permissions, {orgWide} visible to the whole organisation.",
              "{withAccess} Dokumente mit Berechtigungen, {orgWide} für die ganze Organisation sichtbar.",
            ),
            { withAccess: String(report.withAccess), orgWide: String(report.orgWide) },
          )}
        </p>
      )}
      {report && (report.hiddenTotal > 0 || report.hidden.length > 0) && (
        <HiddenReasons report={report} />
      )}
      <p>
        {source.lastAccessSweepAt || source.lastAccessSweepStatus
          ? fill(
              t(
                "Last permission check: {when} · {status}",
                "Letzte Rechteprüfung: {when} · {status}",
              ),
              {
                when: source.lastAccessSweepAt
                  ? new Date(source.lastAccessSweepAt).toLocaleString()
                  : "—",
                status: source.lastAccessSweepStatus
                  ? sweepStatusLabel(source.lastAccessSweepStatus, t)
                  : "—",
              },
            )
          : t("No permission check yet.", "Noch keine Rechteprüfung.")}
      </p>
    </div>
  );
}

/** How many documents nobody may open now (counted from the stored lists),
 *  and why, as the newest finished sync or permission check counted it --
 *  that run counts only what it read, so its reasons may cover fewer. */
function HiddenReasons({ report }: { report: AccessReport }) {
  const t = useT();
  const reasons = report.hidden
    .map((entry) => `${hiddenReasonLabel(entry.reason, t)} (${entry.count})`)
    .join(", ");
  return (
    <p className="text-[color:var(--status-warning)]">
      {fill(t("{count} hidden from everyone", "{count} für niemanden sichtbar"), {
        count: String(report.hiddenTotal),
      })}
      {reasons &&
        (report.reasonsAt
          ? fill(t(" — from the last check on {time}: ", " — laut letzter Prüfung am {time}: "), {
              time: new Date(report.reasonsAt).toLocaleString(),
            })
          : ": ")}
      {reasons}
    </p>
  );
}

/** Whether the source holds documents its switch would show or hide. The
 *  stored document count alone is not enough (it is recounted per sync and
 *  can read 0 while chunks are live): a following source's access report
 *  counts every live document, with a list or hidden. */
export function sourceHoldsDocuments(
  source: Pick<DataSource, "docCount" | "accessReport">,
): boolean {
  const report = source.accessReport;
  return (source.docCount ?? 0) > 0 || (!!report && report.withAccess + report.hiddenTotal > 0);
}

/** The switch in the source's edit drawer; offered only for a connector that
 *  carries access lists. For a source that already holds documents, turning
 *  it on says they stay hidden until their permissions are read (and, when
 *  the connector can read them again, that saving starts that right away);
 *  turning it off says who sees them then. */
export function FollowSourceAccessToggle({
  checked,
  saved,
  holdsDocuments,
  sweepsAccess,
  onChange,
}: {
  checked: boolean;
  /** What the source has now, before this edit is saved. */
  saved: boolean;
  holdsDocuments: boolean;
  /** The connector can read every held document's permissions again. */
  sweepsAccess: boolean;
  onChange: (next: boolean) => void;
}) {
  const t = useT();
  const turningOn = checked && !saved;
  const turningOff = !checked && saved;
  return (
    <div className="mt-4">
      <label className="flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={checked}
          onChange={(e) => onChange(e.target.checked)}
          className="h-4 w-4 accent-[color:var(--primary)]"
        />
        {t("Follow source permissions", "Berechtigungen der Quelle übernehmen")}
      </label>
      {(turningOn || turningOff) && holdsDocuments && (
        <div
          role="note"
          className="mt-2 flex gap-1.5 rounded-md border border-[color:var(--status-warning)]/40 bg-[color:var(--status-warning)]/10 px-2.5 py-2 text-xs text-[color:var(--status-warning)]"
        >
          <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <p>
            {turningOn
              ? t(
                  "Its documents stay hidden until their permissions have been read.",
                  "Die Dokumente bleiben verborgen, bis ihre Berechtigungen gelesen wurden.",
                ) +
                (sweepsAccess
                  ? " " +
                    t(
                      "Saving starts a permission check right away.",
                      "Speichern startet sofort eine Rechteprüfung.",
                    )
                  : "")
              : t(
                  "Turning this off shows these documents to everyone who can use this knowledge base.",
                  "Wenn du das ausschaltest, sehen alle, die diese Wissensdatenbank nutzen dürfen, diese Dokumente.",
                )}
          </p>
        </div>
      )}
    </div>
  );
}

/** Shown where a person searches knowledge and sees only what the whole
 *  organisation may, because their own login at a source is missing. */
export function SourceAccessHintNotice({ hint }: { hint: SourceAccessHint | null | undefined }) {
  const t = useT();
  if (!hint) return null;
  return (
    <div
      role="note"
      className="mb-3 flex items-start gap-2 rounded-md border border-primary/30 bg-primary/5 px-3 py-2 text-xs"
    >
      <Info className="mt-0.5 h-3.5 w-3.5 shrink-0 text-primary" />
      <span>
        {copyFor(hint.connectProvider).connect(t)}{" "}
        <a href="/connections" className="text-primary hover:underline">
          {t("Connections", "Verbindungen")}
        </a>
      </span>
    </div>
  );
}

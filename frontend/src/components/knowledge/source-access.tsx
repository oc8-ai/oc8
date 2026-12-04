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
  line: (t: Translate) => string;
  connect: (t: Translate) => string;
}

const PROVIDER_COPY: Record<string, ProviderCopy> = {
  microsoft: {
    line: (t) =>
      t(
        "Access follows SharePoint permissions; content changes apply within {interval}, permission changes by the next nightly check.",
        "Zugriff folgt den SharePoint-Berechtigungen; Inhaltsänderungen gelten nach {interval}, Rechteänderungen nach der nächsten nächtlichen Prüfung.",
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
        <span>
          {fill(copyFor(provider).line(t), { interval: syncInterval(source.scheduleCron, t) })}
        </span>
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
      {report && report.hidden.length > 0 && <HiddenReasons hidden={report.hidden} />}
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

function HiddenReasons({ hidden }: { hidden: AccessReport["hidden"] }) {
  const t = useT();
  const total = hidden.reduce((sum, entry) => sum + entry.count, 0);
  return (
    <p className="text-[color:var(--status-warning)]">
      {fill(t("{count} hidden from everyone: ", "{count} für niemanden sichtbar: "), {
        count: String(total),
      })}
      {hidden.map((entry) => `${hiddenReasonLabel(entry.reason, t)} (${entry.count})`).join(", ")}
    </p>
  );
}

/** The switch in the source's edit drawer; offered only for a connector that
 *  carries access lists. Turning it on for a source that already holds
 *  documents says they stay hidden until their permissions are read. */
export function FollowSourceAccessToggle({
  checked,
  saved,
  holdsDocuments,
  onChange,
}: {
  checked: boolean;
  /** What the source has now, before this edit is saved. */
  saved: boolean;
  holdsDocuments: boolean;
  onChange: (next: boolean) => void;
}) {
  const t = useT();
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
      {checked && !saved && holdsDocuments && (
        <div className="mt-2 flex gap-1.5 rounded-md border border-[color:var(--status-warning)]/40 bg-[color:var(--status-warning)]/10 px-2.5 py-2 text-xs text-[color:var(--status-warning)]">
          <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <p>
            {t(
              "Its documents stay hidden until their permissions have been read. Saving starts a permission check right away.",
              "Die Dokumente bleiben verborgen, bis ihre Berechtigungen gelesen wurden. Speichern startet sofort eine Rechteprüfung.",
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

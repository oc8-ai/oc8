import { AlertTriangle, Archive, Download, Loader2, ShieldAlert, Upload } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { Warning } from "@/components/data-rights/states";
import { exportBackup } from "@/lib/api";
import { useOrganizationSettings, usePreviewBackup, useRestoreBackup } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** The archive's own manifest carries an "excluded" list (design doc §2.3/§3:
 * audit log, metering, and run evidence blobs never become rows) — read from
 * there rather than hardcoding a second copy that could drift from what the
 * backend actually leaves out. */
function manifestExcluded(manifest: Record<string, unknown> | undefined): string[] {
  const value = manifest?.excluded;
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

/** The manifest's entry for the members' chats with Oscar and what belongs to
 * them (`oc8.backup.oscar`). An archive from before that rule has no such
 * entry, and still carries them. */
const OSCAR_CHATS = "oscar_chats";
/** Its entry for the settings of the organisation, all but the blocked systems. They were
 * in no older archive either, which does not say so. */
const ORGANIZATION_SETTINGS = "organization_settings";
const SAID_IN_WORDS = [OSCAR_CHATS, ORGANIZATION_SETTINGS];
const tablesOf = (excluded: string[]) => excluded.filter((one) => !SAID_IN_WORDS.includes(one));

/** Counts only: whose they are is nobody else's business. */
function LeftOut({
  links,
  logins,
  permissions,
  className,
}: {
  links: number;
  logins: number;
  permissions: number;
  className: string;
}) {
  const t = useT();
  if (links + logins + permissions === 0) return null;
  return (
    <p className={`${className} text-muted-foreground`}>
      {t(
        "Not restored, as people have ended them since the backup. Messenger links:",
        "Nicht wiederhergestellt, weil sie seit der Sicherung jemand beendet hat. Messenger-Verknüpfungen:",
      )}{" "}
      {links}
      {", "}
      {t("own logins:", "eigene Logins:")} {logins}
      {", "}
      {t("permissions taken back:", "zurückgenommene Erlaubnisse:")} {permissions}
    </p>
  );
}

export function BackupPanel() {
  const t = useT();
  const { data: organization } = useOrganizationSettings();

  const [exportPassphrase, setExportPassphrase] = useState("");
  const [exporting, setExporting] = useState(false);
  // Design doc §5.5: the restore button additionally requires a fresh export
  // to have been downloaded in this session. Restore is irreversible and
  // deletes every agent, run and knowledge chunk this company has --
  // requiring a fresh export first removes the most likely way to lose data
  // by accident. This is explicitly NOT enforced server-side: a client
  // cannot be trusted to have actually done it, and pretending otherwise
  // would be theatre. It is a UI accident-guard only, not a security control.
  const [hasExportedThisSession, setHasExportedThisSession] = useState(false);

  const [file, setFile] = useState<File | null>(null);
  const [restorePassphrase, setRestorePassphrase] = useState("");
  const [confirmName, setConfirmName] = useState("");
  const [resultDismissed, setResultDismissed] = useState(false);

  const preview = usePreviewBackup();
  const restore = useRestoreBackup();

  async function handleExport() {
    setExporting(true);
    try {
      const { blob, filename } = await exportBackup(exportPassphrase || undefined);
      // The archive's bytes are in hand as soon as the request above
      // resolves -- that is the meaningful "a fresh export exists" moment,
      // not the browser's own save-as mechanics a couple of lines down.
      setHasExportedThisSession(true);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      a.click();
      URL.revokeObjectURL(url);
      toast.success(t("Backup downloaded", "Sicherung heruntergeladen"), {
        description: filename,
      });
    } catch (err) {
      toast.error(
        err instanceof Error
          ? err.message
          : t("Could not build the archive.", "Archiv konnte nicht erstellt werden."),
      );
    } finally {
      setExporting(false);
    }
  }

  function handleFileChange(selected: File | null) {
    setFile(selected);
    setConfirmName("");
    setRestorePassphrase("");
    restore.reset();
    setResultDismissed(false);
    if (selected) preview.mutate(selected);
    else preview.reset();
  }

  const blockingProblems = preview.data?.problems ?? [];
  const previewSucceeded = preview.isSuccess && file != null;
  const nameMatches =
    organization != null && confirmName.length > 0 && organization.name === confirmName;
  // The backend re-checks confirm_name (and every other invariant) itself
  // before touching a row — this is a courtesy that keeps an operator from
  // firing a request that is certain to fail, not the actual guard.
  const canRestore =
    previewSucceeded && blockingProblems.length === 0 && nameMatches && hasExportedThisSession;

  function handleRestore() {
    if (!file || !canRestore) return;
    restore.mutate(
      { file, confirmName, passphrase: restorePassphrase || undefined },
      {
        onSuccess: () => {
          toast.success(t("Restore complete", "Wiederherstellung abgeschlossen"));
        },
        onError: (err) => {
          toast.error(
            err instanceof Error
              ? err.message
              : t("Restore failed.", "Wiederherstellung fehlgeschlagen."),
          );
        },
      },
    );
  }

  return (
    <Panel className="p-5 md:col-span-2">
      <header className="flex items-start gap-3">
        <div className="grid h-9 w-9 place-items-center rounded-md bg-primary/15 text-primary">
          <Archive className="h-4 w-4" />
        </div>
        <div>
          <h3 className="font-serif text-lg leading-tight">
            {t("Backup and restore", "Sicherung und Wiederherstellung")}
          </h3>
          <p className="mt-0.5 max-w-2xl text-xs text-muted-foreground">
            {t(
              "Export your whole company to one file, or replace it in place from a previously exported file.",
              "Exportiere dein gesamtes Unternehmen in eine Datei oder ersetze es anhand einer zuvor exportierten Datei.",
            )}
          </p>
        </div>
      </header>

      {/* ---- Export ---------------------------------------------------- */}
      <section className="mt-5 rounded-lg border border-border bg-background/40 p-4">
        <h4 className="flex items-center gap-1.5 text-sm font-medium">
          <Download className="h-3.5 w-3.5" />
          {t("Export", "Exportieren")}
        </h4>
        <p className="mt-1 text-xs text-muted-foreground">
          {t(
            "Downloads every agent, department, run history and knowledge item this company holds as one file.",
            "Lädt jeden Agenten, jede Abteilung, jeden Lauf-Verlauf und jeden Wissenseintrag dieses Unternehmens als eine Datei herunter.",
          )}
        </p>
        <p className="mt-1 text-xs text-muted-foreground">
          {t(
            'Chats with Oscar are not in the backup, nor are his notes, proposals, open cards, "always allow" answers and responsibilities, nor runs of other agents that quote an Oscar chat.',
            "Chats mit Oscar sind nicht in der Sicherung, ebenso wenig seine Notizen, Vorschläge, offenen Karten, „Immer erlauben“-Antworten und Aufgaben, die er verfolgt, und Läufe anderer Agenten, die einen Oscar-Chat zitieren.",
          )}
        </p>
        <p className="mt-1 text-xs text-muted-foreground">
          {t(
            "Of the settings only the blocked systems are in the backup. Two-factor authentication, approval of new agents, learning, web search and the others are not.",
            "Von den Einstellungen sind nur die gesperrten Systeme in der Sicherung. Zwei-Faktor-Authentifizierung, Freigabe neuer Agenten, Lernen, Websuche und die übrigen sind es nicht.",
          )}
        </p>

        <label
          htmlFor="backup-export-passphrase"
          className="mt-3 block text-[11px] uppercase tracking-wider text-muted-foreground"
        >
          {t("Passphrase (optional)", "Passphrase (optional)")}
        </label>
        <input
          id="backup-export-passphrase"
          type="password"
          value={exportPassphrase}
          onChange={(e) => setExportPassphrase(e.target.value)}
          autoComplete="new-password"
          spellCheck={false}
          className="mt-1 w-full max-w-sm rounded-md border border-border bg-background px-3 py-1.5 font-mono text-sm"
        />
        <div className="mt-2 flex items-start gap-2 rounded-md border border-[color:var(--status-warning)]/40 bg-[color:var(--status-warning)]/10 p-3 text-xs">
          <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[color:var(--status-warning)]" />
          <p className="text-foreground/90">
            {t(
              "Every export, with or without a passphrase, carries every member's password hash. With a passphrase, the file also carries every provider credential and OAuth token this company holds, encrypted under it — anyone with the file AND the passphrase holds those credentials too. The passphrase cannot be recovered if lost; losing it only costs the secrets, everything else still restores.",
              "Jeder Export, mit oder ohne Passphrase, enthält den Passwort-Hash jedes Mitglieds. Mit Passphrase enthält die Datei zusätzlich jedes Provider-Zugangsdatum und jeden OAuth-Token dieses Unternehmens, damit verschlüsselt — wer Datei UND Passphrase besitzt, besitzt auch diese Zugangsdaten. Eine verlorene Passphrase ist nicht wiederherstellbar; ihr Verlust kostet nur die Zugangsdaten, alles andere lässt sich weiterhin wiederherstellen.",
            )}
          </p>
        </div>

        <button
          type="button"
          disabled={exporting}
          onClick={handleExport}
          className="mt-3 inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground transition hover:opacity-90 disabled:opacity-40"
        >
          {exporting && <Loader2 className="h-3 w-3 animate-spin" />}
          {exporting
            ? t("Building archive…", "Archiv wird erstellt…")
            : t("Download backup", "Sicherung herunterladen")}
        </button>
      </section>

      {/* ---- Restore ----------------------------------------------------- */}
      <section className="mt-4 rounded-lg border border-border bg-background/40 p-4">
        <h4 className="flex items-center gap-1.5 text-sm font-medium">
          <Upload className="h-3.5 w-3.5" />
          {t("Restore", "Wiederherstellen")}
        </h4>
        <div className="mt-1 flex items-start gap-2 rounded-md border border-[color:var(--status-error)]/40 bg-[color:var(--status-error)]/10 p-3 text-xs">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[color:var(--status-error)]" />
          <p className="text-foreground/90">
            {t(
              "This deletes every agent, run and knowledge item this company currently has and replaces them with the contents of the uploaded file. It cannot be undone.",
              "Dies löscht jeden Agenten, jeden Lauf und jeden Wissenseintrag, den dieses Unternehmen derzeit hat, und ersetzt sie durch den Inhalt der hochgeladenen Datei. Dies kann nicht rückgängig gemacht werden.",
            )}
          </p>
        </div>

        <div className="mt-2 flex items-start gap-2 rounded-md border border-[color:var(--status-warning)]/40 bg-[color:var(--status-warning)]/10 p-3 text-xs">
          <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[color:var(--status-warning)]" />
          <p className="text-foreground/90">
            {t(
              "If this archive was taken on a different oc8 instance, restoring it also replaces every member and role this company has with the source instance's — including your own membership. Because those rows carry sign-in identities from the source instance's own login provider, this can remove your own access to this company.",
              "Wurde dieses Archiv auf einer anderen oc8-Instanz erstellt, ersetzt die Wiederherstellung auch jedes Mitglied und jede Rolle dieses Unternehmens durch die der Quellinstanz — einschließlich deiner eigenen Mitgliedschaft. Da diese Zeilen Anmeldeidentitäten des Login-Anbieters der Quellinstanz tragen, kann dies deinen eigenen Zugriff auf dieses Unternehmen entfernen.",
            )}
          </p>
        </div>

        <label
          htmlFor="backup-restore-file"
          className="mt-3 block text-[11px] uppercase tracking-wider text-muted-foreground"
        >
          {t("Archive file", "Archivdatei")}
        </label>
        <input
          id="backup-restore-file"
          type="file"
          accept=".tar.gz,.tgz,application/gzip"
          onChange={(e) => handleFileChange(e.target.files?.[0] ?? null)}
          className="mt-1 w-full max-w-sm text-xs"
        />

        {preview.isPending && (
          <p className="mt-3 flex items-center gap-1.5 text-xs text-muted-foreground">
            <Loader2 className="h-3 w-3 animate-spin" />
            {t("Reading archive…", "Archiv wird gelesen…")}
          </p>
        )}

        {preview.isError && (
          <p className="mt-3 text-xs text-[color:var(--status-error)]">
            {preview.error instanceof Error
              ? preview.error.message
              : t("Could not read the archive.", "Archiv konnte nicht gelesen werden.")}
          </p>
        )}

        {preview.data && (
          <div className="mt-3">
            <p className="text-[11px] uppercase tracking-wider text-muted-foreground">
              {t(
                "Currently in this company → in the archive",
                "Derzeit in diesem Unternehmen → im Archiv",
              )}
            </p>
            <div className="mt-1.5 overflow-hidden rounded-md border border-border">
              <table className="w-full text-xs">
                <thead>
                  <tr className="border-b border-border bg-background/60 text-left text-muted-foreground">
                    <th className="px-3 py-1.5 font-normal">{t("Table", "Tabelle")}</th>
                    <th className="px-3 py-1.5 font-normal">{t("Currently", "Derzeit")}</th>
                    <th className="px-3 py-1.5 font-normal">{t("In archive", "Im Archiv")}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border">
                  {Object.entries(preview.data.table_counts).map(([table, counts]) => (
                    <tr key={table}>
                      <td className="px-3 py-1.5 font-mono">{table}</td>
                      <td className="px-3 py-1.5">{counts.current}</td>
                      <td className="px-3 py-1.5">{counts.archive}</td>
                    </tr>
                  ))}
                  {Object.keys(preview.data.table_counts).length === 0 && (
                    <tr>
                      <td colSpan={3} className="px-3 py-1.5 text-muted-foreground">
                        {t("Nothing on either side.", "Nichts auf beiden Seiten.")}
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>

            {manifestExcluded(preview.data.manifest).includes(OSCAR_CHATS) && (
              <div className="mt-2">
                <Warning>
                  {t(
                    'This archive has no chats with Oscar. After restoring they are missing, also the ones you have now, along with his notes, proposals, open cards, "always allow" answers and responsibilities, and runs of other agents that quote an Oscar chat.',
                    "Dieses Archiv enthält keine Chats mit Oscar. Nach dem Wiederherstellen fehlen sie, auch die jetzigen, ebenso seine Notizen, Vorschläge, offenen Karten, „Immer erlauben“-Antworten und Aufgaben, die er verfolgt, und Läufe anderer Agenten, die einen Oscar-Chat zitieren.",
                  )}
                </Warning>
              </div>
            )}
            <div className="mt-2">
              <Warning>
                {t(
                  "The blocked systems of this archive are added to yours.",
                  "Die gesperrten Systeme dieses Archivs kommen zu deinen dazu.",
                )}{" "}
                {t(
                  "The other settings stay as they are here. On a new installation check them afterwards: two-factor authentication, approval of new agents, learning, web search and the others.",
                  "Die übrigen Einstellungen bleiben, wie sie hier sind. Prüfe sie danach auf einer neuen Installation: Zwei-Faktor-Authentifizierung, Freigabe neuer Agenten, Lernen, Websuche und die übrigen.",
                )}
              </Warning>
            </div>
            <div className="mt-2">
              <Warning>
                {t(
                  "What was waiting or under way at the backup does not go on: open requests come back as expired, runs, flows and lists as ended. Whoever still needs one asks for it again.",
                  "Was bei der Sicherung offen oder in Arbeit war, läuft nicht weiter: Offene Freigaben kommen als abgelaufen zurück, Läufe, Flows und Listen als beendet. Wer etwas davon noch braucht, fragt es neu an.",
                )}
              </Warning>
            </div>
            <div className="mt-2">
              <Warning>
                {t(
                  "Members removed since the backup are in the organisation again afterwards, and everybody has the role and the departments they had then. The result names who came back.",
                  "Wer seit der Sicherung entfernt wurde, ist danach wieder in der Organisation, und alle haben die Rolle und die Abteilungen von damals. Das Ergebnis nennt, wer zurückgekommen ist.",
                )}
              </Warning>
            </div>
            <LeftOut
              links={preview.data.links_left_out}
              logins={preview.data.logins_left_out}
              permissions={preview.data.permissions_left_out}
              className="mt-2"
            />
            {tablesOf(manifestExcluded(preview.data.manifest)).length > 0 && (
              <p className="mt-2 text-[11px] text-muted-foreground">
                {t("Not part of any backup:", "Nicht Teil einer Sicherung:")}{" "}
                {tablesOf(manifestExcluded(preview.data.manifest)).join(", ")}
              </p>
            )}

            {blockingProblems.length > 0 && (
              <div className="mt-2 rounded-md border border-[color:var(--status-error)]/40 bg-[color:var(--status-error)]/10 p-3 text-xs">
                <p className="font-medium text-[color:var(--status-error)]">
                  {t(
                    "This archive cannot be restored:",
                    "Dieses Archiv kann nicht wiederhergestellt werden:",
                  )}
                </p>
                <ul className="mt-1 list-inside list-disc text-foreground/90">
                  {blockingProblems.map((p) => (
                    <li key={p}>{p}</li>
                  ))}
                </ul>
              </div>
            )}

            {preview.data.has_secrets && blockingProblems.length === 0 && (
              <div className="mt-3">
                <label
                  htmlFor="backup-restore-passphrase"
                  className="block text-[11px] uppercase tracking-wider text-muted-foreground"
                >
                  {t("Passphrase", "Passphrase")}
                </label>
                <input
                  id="backup-restore-passphrase"
                  type="password"
                  value={restorePassphrase}
                  onChange={(e) => setRestorePassphrase(e.target.value)}
                  autoComplete="off"
                  spellCheck={false}
                  className="mt-1 w-full max-w-sm rounded-md border border-border bg-background px-3 py-1.5 font-mono text-sm"
                />
                <div className="mt-2 flex items-start gap-2 rounded-md border border-[color:var(--status-warning)]/40 bg-[color:var(--status-warning)]/10 p-3 text-xs">
                  <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[color:var(--status-warning)]" />
                  <p className="text-foreground/90">
                    {t(
                      "This archive carries provider credentials and OAuth tokens, encrypted under this passphrase. Enter it exactly as set at export time — a wrong passphrase fails the whole restore before anything is touched.",
                      "Dieses Archiv enthält Provider-Zugangsdaten und OAuth-Tokens, verschlüsselt mit dieser Passphrase. Gib sie genau wie beim Export ein — eine falsche Passphrase lässt die gesamte Wiederherstellung fehlschlagen, bevor irgendetwas verändert wird.",
                    )}
                  </p>
                </div>
              </div>
            )}

            {blockingProblems.length === 0 && (
              <div className="mt-3">
                <label
                  htmlFor="backup-confirm-name"
                  className="block text-[11px] uppercase tracking-wider text-muted-foreground"
                >
                  {t(
                    "Type this company's name to confirm",
                    "Gib den Namen dieses Unternehmens zur Bestätigung ein",
                  )}
                </label>
                <p className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                  {organization?.name}
                </p>
                <input
                  id="backup-confirm-name"
                  type="text"
                  value={confirmName}
                  onChange={(e) => setConfirmName(e.target.value)}
                  autoComplete="off"
                  spellCheck={false}
                  className="mt-1 w-full max-w-sm rounded-md border border-border bg-background px-3 py-1.5 text-sm"
                />
              </div>
            )}

            {blockingProblems.length === 0 && !hasExportedThisSession && (
              <p className="mt-2 text-[11px] text-[color:var(--status-warning)]">
                {t(
                  "Download a fresh backup above first — restoring is irreversible, and this is the recovery path if it goes wrong.",
                  "Lade oben zuerst eine aktuelle Sicherung herunter — die Wiederherstellung ist unwiderruflich, und das ist der Weg zurück, falls dabei etwas schiefgeht.",
                )}
              </p>
            )}

            <button
              type="button"
              disabled={!canRestore || restore.isPending}
              onClick={handleRestore}
              className="mt-3 inline-flex items-center gap-1.5 rounded-md bg-[color:var(--status-error)] px-3 py-1.5 text-xs font-medium text-white transition hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40"
            >
              {restore.isPending && <Loader2 className="h-3 w-3 animate-spin" />}
              {t("Restore company from backup", "Unternehmen aus Sicherung wiederherstellen")}
            </button>
          </div>
        )}

        {restore.data && !resultDismissed && (
          <div className="mt-4 rounded-md border border-border bg-background/60 p-4 text-xs">
            <div className="flex items-start justify-between gap-3">
              <p className="font-medium">
                {t("Restore complete.", "Wiederherstellung abgeschlossen.")}
              </p>
              <button
                type="button"
                onClick={() => setResultDismissed(true)}
                className="shrink-0 text-muted-foreground transition hover:text-foreground"
              >
                {t("Dismiss", "Schließen")}
              </button>
            </div>
            {restore.data.members_back.length > 0 && (
              <div className="mt-2">
                <Warning>
                  {t(
                    "In the organisation again, with the access they had. Remove whoever should not be:",
                    "Wieder in der Organisation, mit dem Zugang von damals. Entferne, wer es nicht sein soll:",
                  )}{" "}
                  {restore.data.members_back.join(", ")}
                </Warning>
              </div>
            )}
            <ul className="mt-2 space-y-0.5">
              {Object.entries(restore.data.tables).map(([table, count]) => (
                <li key={table} className="flex justify-between font-mono text-[11px]">
                  <span>{table}</span>
                  <span>{count}</span>
                </li>
              ))}
            </ul>
            <p className="mt-2 text-muted-foreground">
              {t("Credentials restored:", "Wiederhergestellte Zugangsdaten:")}{" "}
              {restore.data.secrets_restored}
            </p>
            {restore.data.directory_left_out > 0 && (
              <p className="mt-1 text-muted-foreground">
                {t(
                  "Entries of “Who's who” left out because their name cannot be shown:",
                  "Einträge aus „Wer ist wer“, die fehlen, weil ihr Name nicht gezeigt werden kann:",
                )}{" "}
                {restore.data.directory_left_out}
              </p>
            )}
            <LeftOut
              links={restore.data.links_left_out}
              logins={restore.data.logins_left_out}
              permissions={restore.data.permissions_left_out}
              className="mt-1"
            />
            {restore.data.requests_expired + restore.data.runs_ended > 0 && (
              <p className="mt-1 text-muted-foreground">
                {t(
                  "Ended, as it may already have been carried out since the backup. Ask for it again if you still need it. Open requests:",
                  "Beendet, weil es seit der Sicherung schon ausgeführt sein kann. Frag es neu an, wenn du es noch brauchst. Offene Freigaben:",
                )}{" "}
                {restore.data.requests_expired}
                {", "}
                {t("runs:", "Läufe:")} {restore.data.runs_ended}
              </p>
            )}
            {restore.data.excluded.includes(OSCAR_CHATS) && (
              <p className="mt-1 text-muted-foreground">
                {t(
                  "Chats with Oscar were not restored, nor what belongs to them.",
                  "Chats mit Oscar und was dazugehört wurden nicht wiederhergestellt.",
                )}
              </p>
            )}
            {restore.data.excluded.includes(ORGANIZATION_SETTINGS) && (
              <p className="mt-1 text-muted-foreground">
                {t(
                  "If this is a new installation, check the settings now: two-factor authentication, approval of new agents, learning, web search and the others were not in the backup.",
                  "Ist das eine neue Installation, prüfe jetzt die Einstellungen: Zwei-Faktor-Authentifizierung, Freigabe neuer Agenten, Lernen, Websuche und die übrigen waren nicht in der Sicherung.",
                )}
              </p>
            )}
            {tablesOf(restore.data.excluded).length > 0 && (
              <p className="mt-1 text-muted-foreground">
                {t("Not restored:", "Nicht wiederhergestellt:")}{" "}
                {tablesOf(restore.data.excluded).join(", ")}
              </p>
            )}
          </div>
        )}
      </section>
    </Panel>
  );
}

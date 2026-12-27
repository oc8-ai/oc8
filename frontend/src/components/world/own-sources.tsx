// A person's own calendars and mailboxes in the overview, on Connections: what is
// stored of them, for whom, and the switch of each.
import { Lock } from "lucide-react";
import { toast } from "sonner";

import { Panel } from "@/components/app-shell";
import { fill } from "@/components/connections/texts";
import { LoadFailed, Warning } from "@/components/data-rights/states";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/hooks/use-confirm";
import type { Connection } from "@/lib/connections";
import { useT } from "@/lib/i18n";
import { helpFor, useOwnSources, useSwitchOwn, type OwnSource } from "@/lib/world-own-api";
import { useFocusAfterMore } from "./load-more";
import { feedName, notesStayText, onlyYouText, ownProblemText } from "./own-texts";

type T = (en: string, de: string) => string;
/** Opens the way to sign in again. */
type Reconnect = (integration: string, connectionId: string | null) => void;

function stateText({ state }: OwnSource, t: T): string {
  switch (state) {
    case "offered":
      return t("Not switched on", "Nicht eingeschaltet");
    case "filling":
      return t("Being read", "Wird eingelesen");
    case "live":
      return t("Running", "Läuft");
    case "paused":
      return t("Paused", "Pausiert");
    case "off":
      return t("Off", "Aus");
  }
}

/** What was connected before is offered as an account, not feed by feed. */
function inRows(sources: OwnSource[]): OwnSource[][] {
  const offered = new Map<string, OwnSource[]>();
  const rows: OwnSource[][] = [];
  for (const one of sources) {
    const row = one.state === "offered" ? offered.get(one.account) : undefined;
    if (row) {
      row.push(one);
      continue;
    }
    const begun = [one];
    rows.push(begun);
    if (one.state === "offered") offered.set(one.account, begun);
  }
  return rows;
}

/** Mail that may be missing in the list, so that it says why. */
const isMailAccount = ({ provider, credentialType }: Connection) =>
  provider === "google" || credentialType === "mail_account";

/** Shows nothing to who has no calendar or mailbox connected. */
export function OwnSources({
  connections,
  onReconnect,
}: {
  connections: Connection[] | undefined;
  onReconnect: Reconnect;
}) {
  const t = useT();
  const query = useOwnSources();
  const change = useSwitchOwn();
  const { confirm, ConfirmDialog } = useConfirm();
  const { list, leaving } = useFocusAfterMore<HTMLUListElement>();
  const sources = Array.isArray(query.data) ? query.data : [];
  const failed = query.isError && !query.isFetching;
  if (sources.length === 0 && !failed && !(query.data && connections?.some(isMailAccount))) {
    return null;
  }

  const set = async (button: HTMLElement, row: OwnSource[], on: boolean) => {
    if (change.isOnItsWay()) return;
    if (!on) {
      const ok = await confirm({
        title: fill(t("Switch off {account}?", "{account} ausschalten?"), {
          account: nameOf(row, t),
        }),
        description: [
          t(
            "What oc8 stored of it is deleted. Nothing changes in the account itself, and it stays connected.",
            "Was oc8 davon gespeichert hat, wird gelöscht. Im Konto selbst ändert sich nichts, und es bleibt verbunden.",
          ),
          notesStayText(t),
        ].join(" "),
        confirmLabel: t("Switch off", "Ausschalten"),
        cancelLabel: t("Cancel", "Abbrechen"),
      });
      if (!ok) return;
    }
    leaving(button);
    try {
      await change.mutateAsync({ ids: row.map((one) => one.id), on });
      toast.success(t("Done.", "Erledigt."));
    } catch {
      toast.error(
        t(
          "That did not work. Please try again.",
          "Das hat nicht geklappt. Bitte versuch es erneut.",
        ),
      );
    }
  };

  const title = t("Your calendar and mails", "Dein Kalender und deine Mails");
  return (
    <Panel className="px-4 py-3">
      {ConfirmDialog}
      <section aria-label={title} className="space-y-2">
        <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
          <h3 className="text-sm font-medium">{title}</h3>
          <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
            <Lock className="size-3" aria-hidden />
            {onlyYouText(t)}
          </p>
        </div>
        {sources.length > 0 && (
          <p className="text-sm text-muted-foreground">
            {t(
              "oc8 stores subject, people, time and place, never the text of a mail.",
              "oc8 speichert Betreff, Personen, Zeit und Ort, nie den Text einer Mail.",
            )}
          </p>
        )}
        {failed && (
          <LoadFailed outdated={query.data !== undefined} onRetry={() => void query.refetch()} />
        )}
        {sources.length > 0 && (
          <ul ref={list} className="divide-y divide-border/60 outline-none">
            {inRows(sources).map((row) => (
              <Row
                key={row[0].id}
                row={row}
                busy={change.isPending}
                onSet={set}
                onReconnect={onReconnect}
              />
            ))}
          </ul>
        )}
        <p className="text-xs text-muted-foreground">
          {t(
            "Works with Outlook and IMAP. Gmail, POP3, JMAP and CalDAV are not included yet.",
            "Geht mit Outlook und IMAP. Gmail, POP3, JMAP und CalDAV sind noch nicht dabei.",
          )}
        </p>
      </section>
    </Panel>
  );
}

const feedsOf = (row: OwnSource[], t: T) =>
  [...new Set(row.map(({ feed }) => feedName(feed, t)).filter(Boolean))].join(", ");

/** Which of several is meant, where they are of one account. */
const nameOf = (row: OwnSource[], t: T) => {
  const feeds = feedsOf(row, t);
  return feeds ? `${feeds} (${row[0].account})` : row[0].account;
};

function Row({
  row,
  busy,
  onSet,
  onReconnect,
}: {
  row: OwnSource[];
  busy: boolean;
  onSet: (button: HTMLElement, row: OwnSource[], on: boolean) => Promise<void>;
  onReconnect: Reconnect;
}) {
  const t = useT();
  const [source] = row;
  const { state, account } = source;
  const name = nameOf(row, t);
  const runs = state === "filling" || state === "live";
  const paused = state === "paused";
  // Signing in again resumes it by itself.
  const reconnect =
    paused && ["connect", "agree"].includes(helpFor(source) ?? "") && source.integration;
  return (
    <li className="space-y-2 py-3">
      <div className="flex flex-wrap items-center gap-2">
        <div className="min-w-0 flex-1 basis-40">
          <p className="text-sm font-medium [overflow-wrap:anywhere]">{account}</p>
          <p className="text-xs text-muted-foreground">
            {[feedsOf(row, t), stateText(source, t)].filter(Boolean).join(" · ")}
          </p>
        </div>
        <div className="flex gap-2">
          {reconnect && (
            <Button
              size="sm"
              aria-label={fill(t("Connect {account} again", "{account} erneut verbinden"), {
                account: name,
              })}
              onClick={() => onReconnect(reconnect, source.connectionId)}
            >
              {t("Connect again", "Erneut verbinden")}
            </Button>
          )}
          {!runs && !reconnect && (
            <Button
              size="sm"
              // Not `disabled`: that would take the focus away.
              aria-disabled={busy}
              className="aria-disabled:opacity-50"
              aria-label={fill(
                paused
                  ? t("Try {account} again", "{account} erneut versuchen")
                  : t("Switch on {account}", "{account} einschalten"),
                { account: name },
              )}
              onClick={(event) => void onSet(event.currentTarget, row, true)}
            >
              {paused ? t("Try again", "Erneut versuchen") : t("Switch on", "Einschalten")}
            </Button>
          )}
          {(runs || paused) && (
            <Button
              size="sm"
              variant="outline"
              aria-disabled={busy}
              className="aria-disabled:opacity-50"
              aria-label={fill(t("Switch off {account}", "{account} ausschalten"), {
                account: name,
              })}
              onClick={(event) => void onSet(event.currentTarget, row, false)}
            >
              {t("Switch off", "Ausschalten")}
            </Button>
          )}
        </div>
      </div>
      {source.problem !== null && (runs || paused) && (
        <Warning>
          <p>{ownProblemText(source, !!reconnect, t)}</p>
        </Warning>
      )}
    </li>
  );
}

// A person's own calendars, mailboxes and chats in the overview, on Connections: what is
// stored of them, for whom, and the switch of each.
import { useState } from "react";
import { Lock } from "lucide-react";
import { toast } from "sonner";

import { Panel } from "@/components/app-shell";
import { fill } from "@/components/connections/texts";
import { LoadFailed, Warning } from "@/components/data-rights/states";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/hooks/use-confirm";
import { TEAMS_CHATS, type Connection } from "@/lib/connections";
import { useT } from "@/lib/i18n";
import {
  OWN_FEEDS,
  helpFor,
  useOwnSources,
  useSwitchOwn,
  type OwnSource,
} from "@/lib/world-own-api";
import { useFocusAfterMore } from "./load-more";
import {
  feedName,
  notesStayText,
  onlyYouText,
  ownProblemText,
  signInForChatsText,
} from "./own-texts";

type T = (en: string, de: string) => string;
/** Opens the way to sign in again, with a permission to add ticked. */
type Reconnect = (
  integration: string,
  connectionId: string | null,
  preselect?: typeof TEAMS_CHATS,
) => void;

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

/** Its login lacks a permission that nobody has to give: signing in again adds it. */
const lacksPermission = ({ state, problem }: OwnSource) =>
  (state === "offered" || state === "off") && problem === "scope_missing";

/** What was connected before is offered as an account, not feed by feed. What first needs
 *  a permission is by itself: switching it on would not help. */
function inRows(sources: OwnSource[]): OwnSource[][] {
  const offered = new Map<string, OwnSource[]>();
  const rows: OwnSource[][] = [];
  for (const one of sources) {
    const isOffered = one.state === "offered" && !lacksPermission(one);
    const row = isOffered ? offered.get(one.account) : undefined;
    if (row) {
      row.push(one);
      continue;
    }
    const begun = [one];
    rows.push(begun);
    if (isOffered) offered.set(one.account, begun);
  }
  return rows;
}

/** Mail that may be missing in the list, so that it says why. */
const isMailAccount = ({ provider, credentialType }: Connection) =>
  provider === "google" || credentialType === "mail_account";

/** Shows nothing to who has no calendar, mailbox or chats connected. */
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
  /** What the login of a source may, as far as it is known. */
  const mayNow = ({ connectionId }: OwnSource) =>
    JSON.stringify([connectionId, connections?.find((one) => one.id === connectionId)?.scopes]);
  // Those that were to be switched on and could not, as the list does not tell of it, and
  // what their login was allowed then: with a new one they may.
  const [lacking, setLacking] = useState<Record<string, string>>({});
  const sources = (Array.isArray(query.data) ? query.data : []).map((one) =>
    lacking[one.id] === mayNow(one) &&
    one.problem === null &&
    ["offered", "off"].includes(one.state)
      ? { ...one, problem: "scope_missing" }
      : one,
  );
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
      const ids = row.map((one) => one.id);
      const without = await change.mutateAsync({ ids, on });
      const lack = row.filter(({ id }) => without.includes(id));
      setLacking((were) => ({
        ...Object.fromEntries(Object.entries(were).filter(([id]) => !ids.includes(id))),
        ...Object.fromEntries(lack.map((one) => [one.id, mayNow(one)])),
      }));
      if (without.length < ids.length) toast.success(t("Done.", "Erledigt."));
    } catch {
      toast.error(
        t(
          "That did not work. Please try again.",
          "Das hat nicht geklappt. Bitte versuch es erneut.",
        ),
      );
    }
  };

  const title = t("Your calendar, mails and chats", "Dein Kalender, deine Mails und Chats");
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
              "oc8 stores subject or topic, people, time, place and link, never the text of a mail or a message.",
              "oc8 speichert Betreff oder Thema, Personen, Zeit, Ort und Link, nie den Text einer Mail oder Nachricht.",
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
            "Works with Outlook, Teams and IMAP. Gmail, POP3, JMAP and CalDAV are not included yet.",
            "Geht mit Outlook, Teams und IMAP. Gmail, POP3, JMAP und CalDAV sind noch nicht dabei.",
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
  const lacks = lacksPermission(source);
  // Signing in again resumes it by itself.
  const reconnect =
    (lacks || (paused && ["connect", "agree"].includes(helpFor(source) ?? ""))) &&
    source.integration;
  // One that is off stays off with the new login, so its switch stays too.
  const canSwitchOn = !runs && (!reconnect || state === "off");
  return (
    <li className="py-3">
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
              aria-label={fill(
                lacks
                  ? t("Sign in again for {account}", "Neu anmelden für {account}")
                  : t("Connect {account} again", "{account} erneut verbinden"),
                { account: name },
              )}
              onClick={() =>
                onReconnect(
                  reconnect,
                  source.connectionId,
                  lacks && OWN_FEEDS[source.feed] === "chat" ? TEAMS_CHATS : undefined,
                )
              }
            >
              {lacks ? t("Sign in again", "Neu anmelden") : t("Connect again", "Erneut verbinden")}
            </Button>
          )}
          {canSwitchOn && (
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
      {/* Always there, so that it is read out when it comes. */}
      <div role="status" className="mt-2 text-xs text-muted-foreground empty:hidden">
        {lacks && <p>{signInForChatsText(t)}</p>}
        {source.problem === "no_service" && <p>{ownProblemText(source, false, t)}</p>}
      </div>
      {source.problem !== null && source.problem !== "no_service" && (runs || paused) && (
        <div className="mt-2">
          <Warning>
            <p>{ownProblemText(source, !!reconnect, t)}</p>
          </Warning>
        </div>
      )}
    </li>
  );
}

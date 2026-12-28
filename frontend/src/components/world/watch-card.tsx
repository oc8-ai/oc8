// A watch Oscar prepared in the chat, or the end of one. Only the button here starts or ends
// it, by the way the overview uses. The card brings choices and ids; what they are on is read
// anew, as far as the person may see it now.
import { useRef, useState, type ReactNode } from "react";
import { Link } from "@tanstack/react-router";

import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { ApiError } from "@/lib/api";
import { refusalCode } from "@/lib/data-rights-api";
import { useT } from "@/lib/i18n";
import { useWorldThing } from "@/lib/world-map-api";
import {
  useChangeWatch,
  useNewWatch,
  useWorldWatches,
  type WatchEvent,
  type WatchLink,
  type WorldWatch,
} from "@/lib/world-watch-api";
import { Note } from "./thing-parts";
import { madeText, refusalText } from "./watch-refusals";
import { linkText, listText, whenText, type Watched } from "./watch-texts";
import { heldUpText, nothingText, problemText } from "./world-texts";

type Wanted = ({ refId: string } | { listKind: string; openOnly: boolean }) & {
  events: WatchEvent[];
  link: WatchLink | null;
};

const text = (value: unknown) => (typeof value === "string" && value !== "" ? value : null);
const object = (value: unknown) =>
  typeof value === "object" && value !== null ? (value as Record<string, unknown>) : {};

/** null: not as this app knows it. */
function wantedOf(props: Record<string, unknown>): Wanted | null {
  const [refId, listKind] = [text(props.refId), text(props.listKind)];
  const events = (Array.isArray(props.events) ? props.events : []).map((one) => ({
    kind: text(object(one).kind),
    what: text(object(one).what),
  }));
  const known = events.filter((one): one is WatchEvent => one.kind !== null && one.what !== null);
  if (known.length === 0 || known.length !== events.length) return null;
  let link: WatchLink | null = null;
  if (props.link) {
    const kind = text(object(props.link).kind);
    if (kind === null) return null;
    link = { kind, open: object(props.link).open === true };
  }
  if (refId !== null) return { refId, events: known, link };
  if (listKind === null) return null;
  return { listKind, openOnly: props.openOnly === true, events: known, link };
}

const keysOf = (events: WatchEvent[]) =>
  events
    .map(({ kind, what }) => `${kind}.${what}`)
    .sort()
    .join();

/** Whether it is there already, from this card or another way. */
function isThere(wanted: Wanted, { on, state, agent, openOnly, link, events }: WorldWatch) {
  const isOnIt =
    "refId" in wanted
      ? on.record?.refId === wanted.refId
      : on.listKind === wanted.listKind && openOnly === wanted.openOnly;
  return (
    isOnIt &&
    state === "on" &&
    agent === null &&
    link?.kind === wanted.link?.kind &&
    link?.open === wanted.link?.open &&
    keysOf(events) === keysOf(wanted.events)
  );
}

export function WatchCard({ props }: { props: Record<string, unknown> }) {
  const watchId = text(props.watchId);
  if (props.do === "end" && watchId !== null) return <EndCard watchId={watchId} />;
  const wanted = props.do === "create" ? wantedOf(props) : null;
  if (wanted === null) return null;
  return "refId" in wanted ? <OnThing wanted={wanted} /> : <OnList wanted={wanted} />;
}

function OnThing({ wanted }: { wanted: Wanted & { refId: string } }) {
  const t = useT();
  const query = useWorldThing(wanted.refId);
  const record = query.data?.records.find((one) => one.refId === wanted.refId);
  if (query.data) {
    return (
      <NewCard
        wanted={wanted}
        on={{ kind: "thing", record: record ?? query.data }}
        title={record?.name ?? query.data.name}
      />
    );
  }
  return (
    <Frame title={t("New watch", "Neue Beobachtung")}>
      {!query.isError || query.isFetching ? (
        <LoadingLine text={heldUpText(query, t) ?? undefined} />
      ) : refusalCode(query.error) === "nothing_to_see" ? (
        <Note>{nothingText(t)}</Note>
      ) : (
        <LoadFailed onRetry={() => void query.refetch()} />
      )}
    </Frame>
  );
}

function OnList({ wanted }: { wanted: Wanted & { listKind: string; openOnly: boolean } }) {
  const t = useT();
  const title = listText(wanted.listKind, wanted.openOnly, t);
  return <NewCard wanted={wanted} on={{ kind: "list", record: null }} title={title} />;
}

function NewCard({ wanted, on, title }: { wanted: Wanted; on: Watched["on"]; title: string }) {
  const t = useT();
  const watches = useWorldWatches();
  const make = useNewWatch();
  const isOnItsWay = useRef(false);
  const made = make.data;
  // What the list says counts, once it was read after the answer came: one asked for before
  // may arrive in between, without this one.
  const [answeredAt, setAnsweredAt] = useState(Number.POSITIVE_INFINITY);
  const isListed = watches.dataUpdatedAt > answeredAt;
  const there =
    watches.data?.find(
      (one) => isThere(wanted, one) || (one.id === made?.id && one.state !== "ended"),
    ) ?? (isListed ? undefined : made);
  // Until that is known, a second one could be made unawares.
  const isKnown = watches.isSuccess;
  const start = async () => {
    if (!isKnown || isOnItsWay.current || make.isOnItsWay()) return;
    isOnItsWay.current = true;
    setAnsweredAt(Number.POSITIVE_INFINITY);
    try {
      await make.mutateAsync({ ...wanted, ownLogin: false });
      setAnsweredAt(Date.now());
    } catch {
      // Said below.
    } finally {
      isOnItsWay.current = false;
    }
  };
  return (
    <Frame title={title}>
      <p className="text-xs">{whenText({ on, events: wanted.events }, t)}</p>
      {wanted.link && <p className="text-xs">{linkText(wanted.link, t)}</p>}
      {there ? (
        <p role="status" className="text-xs">
          {madeText(t)}{" "}
          <Link to="/overview" search={{ watch: there.id }} className="text-primary underline">
            {t("To my watches", "Zu meinen Beobachtungen")}
          </Link>
        </p>
      ) : (
        <>
          {made && (
            <p role="status" className="text-xs">
              {t("The watch from here has ended.", "Die Beobachtung von hier ist beendet.")}
            </p>
          )}
          <Note>
            {t(
              "oc8 then tells you. News can take about ten minutes to arrive, and you are only told of what you may see then.",
              "oc8 sagt dir dann Bescheid. Neues kann etwa zehn Minuten brauchen, und du erfährst nur, was du dann sehen darfst.",
            )}
          </Note>
          {make.isError && (
            <p role="alert" className="text-xs text-destructive">
              {refusalText(make.error, false, false, t)}
            </p>
          )}
          {watches.isError && !watches.isFetching && (
            <LoadFailed onRetry={() => void watches.refetch()} />
          )}
          <Button
            size="sm"
            // Not `disabled`: that would take the focus away.
            aria-disabled={!isKnown || make.isSaving}
            className="aria-disabled:opacity-50"
            onClick={() => void start()}
          >
            {t("Start watching", "Beobachtung starten")}
          </Button>
        </>
      )}
    </Frame>
  );
}

function EndCard({ watchId }: { watchId: string }) {
  const t = useT();
  const watches = useWorldWatches();
  const change = useChangeWatch();
  const watch = watches.data?.find((one) => one.id === watchId);
  if (!watch) {
    return (
      <Frame title={t("End a watch", "Beobachtung beenden")}>
        {watches.isSuccess ? (
          <p role="status" className="text-xs">
            {t(
              "This watch is not among yours any more.",
              "Diese Beobachtung ist nicht mehr unter deinen.",
            )}
          </p>
        ) : watches.isError && !watches.isFetching ? (
          <LoadFailed onRetry={() => void watches.refetch()} />
        ) : (
          <LoadingLine text={heldUpText(watches, t) ?? undefined} />
        )}
      </Frame>
    );
  }
  const { on, state, name, openOnly, link } = watch;
  const isFound = state !== "nothing_found";
  const what = !isFound
    ? nothingText(t)
    : (on.record?.name ?? (on.listKind ? listText(on.listKind, openOnly, t) : nothingText(t)));
  // It is gone, as was asked.
  const isGone = change.error instanceof ApiError && change.error.status === 404;
  return (
    <Frame title={name ? `${name}: ${what}` : what}>
      {isFound && <p className="text-xs">{whenText(watch, t)}</p>}
      {isFound && link && <p className="text-xs">{linkText(link, t)}</p>}
      <Note>
        {watch.agent
          ? t(
              "It then no longer starts the agent, and is gone from your watches.",
              "Sie startet den Agenten dann nicht mehr und steht nicht mehr unter deinen Beobachtungen.",
            )
          : t(
              "You are then no longer told, and what it has found is gone.",
              "Du bekommst dann nicht mehr Bescheid, und was sie gefunden hat, ist weg.",
            )}
      </Note>
      {change.isError && !isGone && (
        <p role="alert" className="text-xs text-destructive">
          {problemText(null, t)}
        </p>
      )}
      <Button
        size="sm"
        variant="outline"
        aria-disabled={change.isPending}
        className="aria-disabled:opacity-50"
        onClick={() => !change.isPending && change.mutate({ id: watchId, change: "end" })}
      >
        {t("End this watch", "Beobachtung beenden")}
      </Button>
    </Frame>
  );
}

function Frame({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Card className="space-y-1.5 p-3 text-sm [overflow-wrap:anywhere]">
      <div className="font-medium">{title}</div>
      {children}
    </Card>
  );
}

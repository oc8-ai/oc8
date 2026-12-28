// The page of a thing: what it is and what is going on first, everything else
// below or beside. In one column on a phone, in the order of importance.
import { useEffect, useRef, useState } from "react";
import { Link, useCanGoBack, useRouter } from "@tanstack/react-router";
import { ArrowLeft, Bot, Eye, RefreshCw } from "lucide-react";

import { Panel } from "@/components/app-shell";
import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { DiscussWithCopilot } from "@/components/conversation/discuss-with-copilot";
import { Button } from "@/components/ui/button";
import { ApiError } from "@/lib/api";
import { refusalCode } from "@/lib/data-rights-api";
import { useMaySomewhere } from "@/lib/governance-hooks";
import { useT } from "@/lib/i18n";
import { isUuid } from "@/lib/ids";
import { cn } from "@/lib/utils";
import { useRefreshThing, useWorldThing, type WorldThing } from "@/lib/world-map-api";
import { CommissionDialog } from "./commission-dialog";
import { Notice, OverviewGate } from "./overview-gate";
import { OwnSection } from "./own-section";
import {
  BelongsTogether,
  CorrectionsSection,
  NotTheSame,
  SuggestionsSection,
  useCorrecting,
} from "./thing-correct";
import { BUTTON, SystemLink, useStanding } from "./thing-parts";
import { NotesSection } from "./thing-notes";
import { QueriesSection } from "./thing-queries";
import { ReadersSection } from "./thing-readers";
import { DetailsSection, HistorySection, LinkedSection, OpenSection } from "./thing-sections";
import { useReturnFocus } from "./return-focus";
import { useSharing, type Sharing } from "./share-dialog";
import { WatchDialog } from "./watch-dialog";
import {
  heldUpText,
  inOrder,
  kindName,
  nothingText,
  ownLoginText,
  roleName,
  silentIn,
  silentText,
} from "./world-texts";

export function ThingPage({ refId }: { refId: string }) {
  return (
    <div className="space-y-4">
      <Back />
      <OverviewGate>
        {(state) =>
          // Also open to who has only something of their own: no thing is theirs to see.
          state.on && isUuid(refId) ? (
            <Loaded refId={refId} mayCorrect={state.mayCorrect} own={state.own} />
          ) : (
            <NothingHere />
          )
        }
      </OverviewGate>
    </div>
  );
}

/** To the list as it was, or wherever the person came from. */
function Back() {
  const t = useT();
  const router = useRouter();
  const canGoBack = useCanGoBack();
  const look =
    "inline-flex items-center gap-1.5 text-sm text-muted-foreground transition hover:text-foreground";
  const inside = (
    <>
      <ArrowLeft className="size-4" aria-hidden /> {t("Back", "Zurück")}
    </>
  );
  return canGoBack ? (
    <button type="button" onClick={() => router.history.back()} className={look}>
      {inside}
    </button>
  ) : (
    <Link to="/overview" className={look}>
      {inside}
    </Link>
  );
}

/** Hidden, gone or never there: which of them, is not said. */
function NothingHere({
  silent = [],
  isReading = false,
  onRetry,
}: {
  silent?: string[];
  isReading?: boolean;
  onRetry?: () => void;
}) {
  const t = useT();
  return (
    <Notice>
      <p className="text-sm">{nothingText(t)}</p>
      {silent.length > 0 && (
        <>
          <p className="text-xs text-muted-foreground">{silentText(silent, t)}</p>
          <button
            type="button"
            aria-disabled={isReading}
            onClick={() => !isReading && onRetry?.()}
            className={BUTTON}
          >
            {t("Try again", "Erneut versuchen")}
          </button>
        </>
      )}
    </Notice>
  );
}

function Loaded({ refId, mayCorrect, own }: { refId: string; mayCorrect: boolean; own: boolean }) {
  const t = useT();
  const query = useWorldThing(refId);
  // Also while it only waits to be read: there is no connection.
  const isReading = query.fetchStatus !== "idle";
  const correcting = useCorrecting(isReading);
  const mayStart = useMaySomewhere()("run:start");
  const [commissioning, setCommissioning] = useState(false);
  const [watching, setWatching] = useState(false);
  const { openedBy, onCloseAutoFocus } = useReturnFocus();
  const target = query.data && ({ on: "thing", thing: query.data, refId } as const);
  // Also when it was here a moment ago: what was read then is not theirs to see now.
  const gone = refusalCode(query.error) === "nothing_to_see";
  const sharing = useSharing({ thing: query.data, refId, gone });
  const failed = query.isError && !query.isFetching;
  const heldUp = heldUpText(query, t);
  const retry = () => void query.refetch();
  return (
    <>
      {gone ? (
        <NothingHere silent={silentIn(query.error)} isReading={isReading} onRetry={retry} />
      ) : query.data ? (
        <>
          {failed && <LoadFailed outdated onRetry={retry} />}
          {heldUp && (
            <p role="status" className="text-xs text-muted-foreground">
              {heldUp}
            </p>
          )}
          <Thing
            thing={query.data}
            refId={refId}
            isFetching={query.isFetching}
            isReading={isReading}
            own={own}
            correcting={mayCorrect ? correcting : null}
            onCommission={mayStart ? () => setCommissioning(true) : null}
            onWatch={(button) => {
              openedBy(button);
              setWatching(true);
            }}
            onShare={sharing.onShare}
          />
        </>
      ) : (
        <Notice>
          {failed ? <LoadFailed onRetry={retry} /> : <LoadingLine text={heldUp ?? undefined} />}
        </Notice>
      )}
      {/* Here, so that they outlive a thing that is read anew. */}
      <CommissionDialog refId={refId} open={commissioning} onOpenChange={setCommissioning} />
      {target && (
        <WatchDialog
          target={target}
          open={watching && !gone}
          onOpenChange={setWatching}
          onCloseAutoFocus={onCloseAutoFocus}
        />
      )}
      {sharing.dialog}
      {correcting.dialog}
    </>
  );
}

function Thing({
  thing,
  refId,
  isFetching,
  isReading,
  own,
  correcting,
  onCommission,
  onWatch,
  onShare,
}: {
  thing: WorldThing;
  refId: string;
  isFetching: boolean;
  isReading: boolean;
  /** The person has appointments or mails of their own. */
  own: boolean;
  correcting: ReturnType<typeof useCorrecting> | null;
  onCommission: (() => void) | null;
  onWatch: (button: HTMLElement) => void;
  onShare: Sharing["onShare"];
}) {
  const { records } = thing;
  const kinds = inOrder([
    ...new Set([...thing.links.map((link) => link.record.kind), ...thing.moreOf]),
  ]);
  const beside =
    records.length > 1 || records.some((one) => one.facts.length > 0) || kinds.includes("person");
  return (
    <>
      <Head
        thing={thing}
        refId={refId}
        isFetching={isFetching}
        onCommission={onCommission}
        onWatch={onWatch}
      />
      <OpenSection thing={thing} />
      <div
        className={cn(
          "grid items-start gap-4",
          beside && "lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]",
        )}
      >
        {beside && (
          <div className="min-w-0 space-y-4">
            <DetailsSection
              records={records}
              actions={(record) =>
                correcting && (
                  <NotTheSame record={record} records={records} correcting={correcting} />
                )
              }
            />
            {kinds.includes("person") && <LinkedSection thing={thing} kind="person" />}
          </div>
        )}
        <div className="min-w-0 space-y-4">
          {kinds
            .filter((kind) => kind !== "person")
            .map((kind) => (
              <LinkedSection key={kind} thing={thing} kind={kind} />
            ))}
          <QueriesSection
            key={records.map((record) => record.refId).join()}
            thing={thing}
            isReading={isReading}
          />
          {own && <OwnSection refId={refId} onShare={onShare} />}
          <NotesSection thing={thing} refId={refId} />
          <HistorySection thing={thing} />
          {correcting && <SuggestionsSection thing={thing} correcting={correcting} />}
          {correcting && <CorrectionsSection thing={thing} correcting={correcting} />}
        </div>
      </div>
      <div className="flex flex-wrap items-start gap-2">
        {correcting && <BelongsTogether thing={thing} correcting={correcting} />}
        <ReadersSection refId={refId} />
      </div>
    </>
  );
}

function Head({
  thing,
  refId,
  isFetching,
  onCommission,
  onWatch,
}: {
  thing: WorldThing;
  refId: string;
  isFetching: boolean;
  onCommission: (() => void) | null;
  onWatch: (button: HTMLElement) => void;
}) {
  const t = useT();
  const standing = useStanding();
  const refresh = useRefreshThing(refId);
  // The link that led here is gone, and the focus with it.
  const name = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (document.activeElement === document.body) name.current?.focus({ preventScroll: true });
  }, []);
  const { records } = thing;
  const about = [
    kindName(thing.kind, t),
    ...thing.roles.map((role) => roleName(role, t)),
    ...records.flatMap(standing),
  ].filter(Boolean);
  const notes: string[] = [];
  if (thing.silent.length > 0) notes.push(silentText(thing.silent, t));
  if (thing.byOwnLogin) notes.push(ownLoginText(t));
  const systems = records.map((record) => record.system);
  return (
    <Panel className="p-5">
      <div data-testid="thing-head" className="space-y-2">
        <div className="flex items-start justify-between gap-3">
          <h2
            ref={name}
            tabIndex={-1}
            className="min-w-0 font-serif text-xl outline-none [overflow-wrap:anywhere]"
          >
            {thing.name}
          </h2>
          <button
            type="button"
            onClick={() => !isFetching && void refresh()}
            // Not `disabled`: that would take the focus away.
            aria-disabled={isFetching}
            aria-label={t("Refresh", "Aktualisieren")}
            title={t("Refresh", "Aktualisieren")}
            className="grid size-9 shrink-0 place-items-center rounded-md border border-border text-muted-foreground transition hover:text-foreground aria-disabled:opacity-50"
          >
            <RefreshCw className={cn("size-4", isFetching && "animate-spin")} aria-hidden />
          </button>
        </div>
        <p className="text-sm text-muted-foreground [overflow-wrap:anywhere]">
          {[...new Set(about)].join(" · ")}
        </p>
        <div className="flex flex-wrap gap-x-4 gap-y-1">
          {records.map((record) => (
            <SystemLink
              key={record.refId}
              card={record}
              exact={systems.filter((system) => system === record.system).length > 1}
            />
          ))}
        </div>
        {notes.length > 0 && (
          <p role="status" className="text-xs text-muted-foreground">
            {notes.join(" ")}
          </p>
        )}
        <div className="flex flex-wrap gap-2 pt-1 empty:hidden">
          <DiscussWithCopilot
            kind="thing"
            id={refId}
            label={thing.name}
            text={t("Ask Oscar about it", "Oscar dazu fragen")}
          />
          {onCommission && (
            <Button type="button" variant="outline" onClick={onCommission}>
              <Bot aria-hidden />
              {t("Commission an agent", "Agenten beauftragen")}
            </Button>
          )}
          <Button type="button" variant="outline" onClick={(event) => onWatch(event.currentTarget)}>
            <Eye aria-hidden />
            {t("Watch", "Beobachten")}
          </Button>
        </div>
      </div>
    </Panel>
  );
}

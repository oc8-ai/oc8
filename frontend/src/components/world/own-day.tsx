// "My day": the person's own appointments of today and the next days, their latest mails
// and their chats. Each part is loaded by itself: one that is slow or fails takes no other
// along.
import { useEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { useRouter } from "@tanstack/react-router";
import { Lock } from "lucide-react";
import { toast } from "sonner";

import { LoadingLine } from "@/components/data-rights/states";
import { useLang, useT } from "@/lib/i18n";
import { usePerson, useWorldState } from "@/lib/world-map-api";
import {
  chatsAmong,
  isToCome,
  kindsRead,
  useLookAtOwn,
  useOwnAppointments,
  useOwnChats,
  useOwnMails,
  type OwnSource,
} from "@/lib/world-own-api";
import { LoadMore, useFocusAfterMore } from "./load-more";
import { OwnRows } from "./own-rows";
import { useSharing, type Sharing } from "./share-dialog";
import { Nothing, ReadAgain, StandingLine, hasFailed, useOwnStanding } from "./own-standing";
import { asOfText, byDay, dayName, localDay, localIso, midnight, onlyYouText } from "./own-texts";
import { SharedByMe } from "./shared-by-me";
import { BUTTON, Note, Section } from "./thing-parts";
import { heldUpText } from "./world-texts";

/** After today. */
const DAYS_AHEAD = 7;

/** Also when the page stays open over midnight. */
function useToday(): string {
  const [today, setToday] = useState(() => localDay(new Date()));
  useEffect(() => {
    const look = () => setToday(localDay(new Date()));
    const timer = window.setInterval(look, 60_000);
    document.addEventListener("visibilitychange", look);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", look);
    };
  }, []);
  return today;
}

/** How often it is read again while somebody looks at it. */
const EVERY = 5 * 60_000;
/** The window and the page tell of the same return, one after the other. */
const JUST_NOW = 10_000;

/** Reads a list again when the person comes back to it, and now and then meanwhile. */
function useFresh(
  query: { look: (held: () => boolean) => unknown; dataUpdatedAt: number },
  list: RefObject<HTMLElement | null>,
) {
  const now = useRef(query);
  useEffect(() => {
    now.current = query;
  });
  useEffect(() => {
    const look = () => {
      if (document.visibilityState === "hidden") return;
      if (Date.now() - now.current.dataUpdatedAt < JUST_NOW) return;
      // Who opened a mail in a new tab comes back to its row.
      void now.current.look(() => !!list.current?.contains(document.activeElement));
    };
    const timer = window.setInterval(look, EVERY);
    window.addEventListener("focus", look);
    document.addEventListener("visibilitychange", look);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", look);
      document.removeEventListener("visibilitychange", look);
    };
  }, [list]);
}

/** Who has opened the page in this window, and where: until the address is another. */
const opened = new WeakMap<object, string>();

/** Calls `onOpen` once each time the person comes to the page, and sees it. A part that is
 *  only drawn anew at the same address was not opened. */
function useOnceOpened(onOpen: () => Promise<unknown>) {
  const person = usePerson();
  const router = useRouter();
  useEffect(() => {
    if (person === null) return;
    const placeNow = () => {
      const { pathname, search } = router.state.location;
      return JSON.stringify([person, pathname, (search as { tab?: string }).tab]);
    };
    const place = placeNow();
    const open = () => {
      if (document.visibilityState === "hidden") return;
      document.removeEventListener("visibilitychange", open);
      if (opened.get(router) === place) return;
      opened.set(router, place);
      // Nobody asked for it: what is there says from when it is.
      onOpen().catch(() => undefined);
    };
    document.addEventListener("visibilitychange", open);
    open();
    return () => {
      document.removeEventListener("visibilitychange", open);
      if (placeNow() !== place) opened.delete(router);
    };
  }, [person, router, onOpen]);
}

export function OwnDay() {
  const t = useT();
  const looking = useLookAtOwn();
  const { ask, look } = looking;
  useOnceOpened(ask);
  const own = useOwnStanding((sources) => look !== null && !look.isLate && isToCome(look, sources));
  const kinds = kindsRead(own.sources);
  const sharing = useSharing();
  // Only an entry of the overview can be shared to.
  const isOn = useWorldState().data?.on === true;
  const onShare = isOn ? sharing.onShare : undefined;
  return (
    <div className="space-y-4">
      <div className="space-y-1 px-1">
        <p className="flex items-center gap-1.5 text-sm text-muted-foreground">
          <Lock className="size-3.5" aria-hidden />
          {onlyYouText(t)}
        </p>
        <StandingLine own={own} />
      </div>
      {(kinds === null || kinds.has("appointment")) && <Appointments own={own} onShare={onShare} />}
      {(kinds === null || kinds.has("mail")) && <Mails own={own} onShare={onShare} />}
      {chatsAmong(own.sources).length > 0 && (
        <Chats own={own} looking={looking} onShare={onShare} />
      )}
      <SharedByMe always={isOn} />
      {sharing.dialog}
    </div>
  );
}

type Own = ReturnType<typeof useOwnStanding>;
type OnShare = Sharing["onShare"] | undefined;

function Appointments({ own, onShare }: { own: Own; onShare: OnShare }) {
  const t = useT();
  const { lang } = useLang();
  const today = useToday();
  const query = useOwnAppointments(
    today,
    localIso(midnight(today)),
    localIso(midnight(today, DAYS_AHEAD + 1)),
  );
  const { list, leaving } = useFocusAfterMore<HTMLDivElement>();
  useFresh(query, list);
  const heldUp = heldUpText(query, t);
  const title = t("Today", "Heute");
  if (!query.entries) {
    return (
      <Section title={title}>
        {hasFailed(query) ? (
          <ReadAgain queries={[query]} />
        ) : (
          <LoadingLine text={heldUp ?? undefined} />
        )}
      </Section>
    );
  }
  const days = byDay(query.entries, today);
  const now = days.get(today);
  const later = [...days].filter(([day]) => day !== today);
  return (
    <>
      <Section title={title}>
        {now ? (
          <OwnRows entries={now} under={today} withThings onShare={onShare} />
        ) : (
          <Nothing own={own} lists={[query]} reached={later.length > 0}>
            {t("Nothing planned for today.", "Heute steht nichts an.")}
          </Nothing>
        )}
        {!query.isFetchNextPageError && <ReadAgain queries={[query]} />}
      </Section>
      <Section title={t("The next 7 days", "Die nächsten 7 Tage")}>
        {later.length === 0 && !query.hasNextPage && (
          <Nothing own={own} lists={[query]}>
            {t("Nothing planned yet.", "Noch steht nichts an.")}
          </Nothing>
        )}
        <div ref={list} className="space-y-3 outline-none empty:hidden">
          {later.map(([day, entries]) => (
            <div key={day} className="space-y-2">
              <h4 className="text-xs font-medium text-muted-foreground">
                {dayName(day, today, t, lang)}
              </h4>
              <OwnRows entries={entries} under={day} withThings onShare={onShare} />
            </div>
          ))}
        </div>
        {query.isFetchNextPageError ? (
          <ReadAgain queries={[query]} />
        ) : (
          query.hasNextPage && (
            <LoadMore
              loading={query.isFetchingNextPage}
              onClick={(button) => {
                leaving(button);
                void query.fetchNextPage();
              }}
              className={BUTTON}
            />
          )
        )}
        {heldUp && <Note>{heldUp}</Note>}
      </Section>
    </>
  );
}

type Latest = ReturnType<typeof useOwnMails>;

function Mails({ own, onShare }: { own: Own; onShare: OnShare }) {
  const t = useT();
  return (
    <LatestOnes
      own={own}
      onShare={onShare}
      query={useOwnMails()}
      title={t("Latest mails", "Neueste Mails")}
      nothing={t("No mails yet.", "Noch keine Mails.")}
    />
  );
}

type Looking = ReturnType<typeof useLookAtOwn>;

function Chats({ own, looking, onShare }: { own: Own; looking: Looking; onShare: OnShare }) {
  const t = useT();
  return (
    <LatestOnes
      own={own}
      onShare={onShare}
      query={useOwnChats()}
      title={t("Chats", "Chats")}
      nothing={t("No chats yet.", "Noch keine Chats.")}
    >
      <AsOf sources={chatsAmong(own.sources)} looking={looking} />
    </LatestOnes>
  );
}

/** From when the chats are, and the way to have them read again. */
function AsOf({ sources, looking }: { sources: OwnSource[]; looking: Looking }) {
  const t = useT();
  const { lang } = useLang();
  const today = useToday();
  /** Somebody pressed the button, and so waits for an answer. */
  const [pressed, setPressed] = useState(false);
  const { ask, isAsking, look } = looking;
  const toCome = look !== null && isToCome(look, sources);
  const busy = isAsking || (toCome && !look.isLate);
  const asOf = asOfText(sources, today, t, lang);

  const press = async () => {
    if (busy) return;
    setPressed(true);
    try {
      await ask();
    } catch {
      setPressed(false);
      toast.error(
        t(
          "That did not work. Please try again.",
          "Das hat nicht geklappt. Bitte versuch es erneut.",
        ),
      );
    }
  };

  let said: string | null = null;
  // When the page is opened, it is only told once something is known to be read.
  if (busy && (toCome || pressed)) said = t("Being read …", "Wird gelesen …");
  else if (toCome && sources.every((one) => one.problem === null)) {
    said = t(
      "This takes a while. What is new appears here by itself.",
      "Das dauert gerade länger. Neues erscheint hier von selbst.",
    );
  } else if (pressed && look?.isHeld && !look.isLate) {
    said = t(
      "This was only just tried. Please try again in a few minutes.",
      "Das wurde gerade erst versucht. Versuch es in ein paar Minuten noch einmal.",
    );
  }
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground empty:hidden">
      {asOf && <p>{asOf}</p>}
      {sources.some((one) => one.state === "live") && (
        <button
          type="button"
          // Not `disabled`: that would take the focus away.
          aria-disabled={busy}
          aria-label={t("Refresh chats", "Chats aktualisieren")}
          onClick={() => void press()}
          className={BUTTON}
        >
          {t("Refresh", "Aktualisieren")}
        </button>
      )}
      {/* Always there, so that what changes in it is read out. */}
      <p role="status">{said}</p>
    </div>
  );
}

/** A list with the latest on top. `children`: what is said of it above. */
function LatestOnes({
  own,
  onShare,
  query,
  title,
  nothing,
  children,
}: {
  own: Own;
  onShare: OnShare;
  query: Latest;
  title: string;
  nothing: string;
  children?: ReactNode;
}) {
  const t = useT();
  const { entries } = query;
  const { list, leaving } = useFocusAfterMore<HTMLUListElement>();
  useFresh(query, list);
  const heldUp = heldUpText(query, t);
  return (
    <Section title={title}>
      {children}
      {entries && entries.length > 0 && (
        <OwnRows list={list} entries={entries} withThings onShare={onShare} />
      )}
      {entries?.length === 0 && !query.hasNextPage && (
        <Nothing own={own} lists={[query]}>
          {nothing}
        </Nothing>
      )}
      <ReadAgain queries={[query]} />
      {!entries && !hasFailed(query) && <LoadingLine text={heldUp ?? undefined} />}
      {/* Stays when a reading in the background fails: it may have the focus. */}
      {query.hasNextPage && !query.isFetchNextPageError && (
        <LoadMore
          loading={query.isFetchingNextPage}
          onClick={(button) => {
            leaving(button);
            void query.fetchNextPage();
          }}
          className={BUTTON}
        />
      )}
      {entries && heldUp && <Note>{heldUp}</Note>}
    </Section>
  );
}

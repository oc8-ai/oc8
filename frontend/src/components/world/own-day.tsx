// "My day": the person's own appointments of today and the next days, and their latest
// mails. Each part is loaded by itself: one that is slow or fails takes no other along.
import { useEffect, useRef, useState, type RefObject } from "react";
import { Lock } from "lucide-react";

import { LoadingLine } from "@/components/data-rights/states";
import { useLang, useT } from "@/lib/i18n";
import { kindsRead, useOwnAppointments, useOwnMails } from "@/lib/world-own-api";
import { LoadMore, useFocusAfterMore } from "./load-more";
import { OwnRows } from "./own-rows";
import { Nothing, ReadAgain, StandingLine, hasFailed, useOwnStanding } from "./own-standing";
import { byDay, dayName, localDay, localIso, midnight, onlyYouText } from "./own-texts";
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

export function OwnDay() {
  const t = useT();
  const own = useOwnStanding();
  const kinds = kindsRead(own.sources);
  return (
    <div className="space-y-4">
      <div className="space-y-1 px-1">
        <p className="flex items-center gap-1.5 text-sm text-muted-foreground">
          <Lock className="size-3.5" aria-hidden />
          {onlyYouText(t)}
        </p>
        <StandingLine own={own} />
      </div>
      {(kinds === null || kinds.has("appointment")) && <Appointments own={own} />}
      {(kinds === null || kinds.has("mail")) && <Mails own={own} />}
    </div>
  );
}

type Own = ReturnType<typeof useOwnStanding>;

function Appointments({ own }: { own: Own }) {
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
          <OwnRows entries={now} under={today} withThings />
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
              <OwnRows entries={entries} under={day} withThings />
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

function Mails({ own }: { own: Own }) {
  const t = useT();
  const query = useOwnMails();
  const { entries } = query;
  const { list, leaving } = useFocusAfterMore<HTMLUListElement>();
  useFresh(query, list);
  const heldUp = heldUpText(query, t);
  return (
    <Section title={t("Latest mails", "Neueste Mails")}>
      {entries && entries.length > 0 && <OwnRows list={list} entries={entries} withThings />}
      {entries?.length === 0 && !query.hasNextPage && (
        <Nothing own={own} lists={[query]}>
          {t("No mails yet.", "Noch keine Mails.")}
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

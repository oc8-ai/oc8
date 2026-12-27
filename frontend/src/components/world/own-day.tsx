// "My day": the person's own appointments of today and the next days, and their latest
// mails. Each part is loaded by itself: one that is slow or fails takes no other along.
import { useEffect, useState } from "react";
import { Link } from "@tanstack/react-router";
import { Lock } from "lucide-react";

import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { useLang, useT } from "@/lib/i18n";
import {
  helpFor,
  kindsRead,
  useOwnAppointments,
  useOwnMails,
  useOwnSources,
} from "@/lib/world-own-api";
import { LoadMore, useFocusAfterMore } from "./load-more";
import { OwnRows } from "./own-rows";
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

export function OwnDay() {
  const t = useT();
  const { data: sources } = useOwnSources();
  const kinds = kindsRead(sources);
  const filling = sources?.some((one) => one.state === "filling");
  const stopped = sources?.some((one) => one.state === "paused" && helpFor(one) !== "wait");
  return (
    <div className="space-y-4">
      <div className="space-y-1 px-1">
        <p className="flex items-center gap-1.5 text-sm text-muted-foreground">
          <Lock className="size-3.5" aria-hidden />
          {onlyYouText(t)}
        </p>
        <div role="status">
          {filling && (
            <Note>
              {t(
                "Your account is still being read. More will appear here.",
                "Dein Konto wird noch eingelesen. Hier kommt noch mehr dazu.",
              )}
            </Note>
          )}
        </div>
        {stopped && (
          <Note>
            {t(
              "One of your accounts is not being read.",
              "Eines deiner Konten wird nicht gelesen.",
            )}{" "}
            <Link
              to="/connections"
              className="underline underline-offset-2 transition hover:text-foreground"
            >
              {t("Go to Connections", "Zu den Verbindungen")}
            </Link>
          </Note>
        )}
      </div>
      {(kinds === null || kinds.has("appointment")) && <Appointments />}
      {(kinds === null || kinds.has("mail")) && <Mails />}
    </div>
  );
}

function Appointments() {
  const t = useT();
  const { lang } = useLang();
  const today = useToday();
  const query = useOwnAppointments(
    today,
    localIso(midnight(today)),
    localIso(midnight(today, DAYS_AHEAD + 1)),
  );
  const { list, leaving } = useFocusAfterMore<HTMLDivElement>();
  const heldUp = heldUpText(query, t);
  const title = t("Today", "Heute");
  if (!query.entries) {
    return (
      <Section title={title}>
        {query.isError && !query.isFetching ? (
          <LoadFailed onRetry={() => void query.refetch()} />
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
          <p className="text-sm text-muted-foreground">
            {t("Nothing planned for today.", "Heute steht nichts an.")}
          </p>
        )}
      </Section>
      <Section title={t("The next 7 days", "Die nächsten 7 Tage")}>
        {later.length === 0 && !query.hasNextPage && (
          <p className="text-sm text-muted-foreground">
            {t("Nothing planned yet.", "Noch steht nichts an.")}
          </p>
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
        {query.isError && !query.isFetching ? (
          <LoadFailed onRetry={() => void query.fetchNextPage()} />
        ) : (
          query.hasNextPage && (
            <LoadMore
              loading={query.isFetching}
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

function Mails() {
  const t = useT();
  const query = useOwnMails();
  const { entries } = query;
  const { list, leaving } = useFocusAfterMore<HTMLUListElement>();
  const heldUp = heldUpText(query, t);
  const failed = query.isError && !query.isFetching;
  return (
    <Section title={t("Latest mails", "Neueste Mails")}>
      {entries && entries.length > 0 && <OwnRows list={list} entries={entries} withThings />}
      {entries?.length === 0 && !query.hasNextPage && (
        <p className="text-sm text-muted-foreground">{t("No mails yet.", "Noch keine Mails.")}</p>
      )}
      {failed ? (
        <LoadFailed onRetry={() => void (entries ? query.fetchNextPage() : query.refetch())} />
      ) : !entries ? (
        <LoadingLine text={heldUp ?? undefined} />
      ) : (
        query.hasNextPage && (
          <LoadMore
            loading={query.isFetching}
            onClick={(button) => {
              leaving(button);
              void query.fetchNextPage();
            }}
            className={BUTTON}
          />
        )
      )}
      {entries && heldUp && <Note>{heldUp}</Note>}
    </Section>
  );
}

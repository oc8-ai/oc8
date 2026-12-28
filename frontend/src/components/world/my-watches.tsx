// "My watches" on the company overview: what they are on, how they stand and what is new.
// Folded up until somebody opens it or a notice leads here.
import { useEffect, useId, useRef, useState } from "react";
import { Link, useLocation } from "@tanstack/react-router";
import { ChevronDown, ChevronRight } from "lucide-react";
import { toast } from "sonner";

import { Panel } from "@/components/app-shell";
import { fill } from "@/components/connections/texts";
import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { useConfirm } from "@/hooks/use-confirm";
import { ApiError } from "@/lib/api";
import { useLang, useT } from "@/lib/i18n";
import {
  useChangeWatch,
  useWatchLookedAt,
  useWatchNews,
  useWorldWatches,
  type WorldWatch,
} from "@/lib/world-watch-api";
import { LoadMore, useFocusAfterMore } from "./load-more";
import { BUTTON, LIST, Note } from "./thing-parts";
import { Line } from "./thing-sections";
import { linkText, listText, whenText, restsText } from "./watch-texts";
import {
  formatCount,
  formatWhen,
  heldUpText,
  nothingText,
  ownLoginText,
  problemText,
  silentText,
} from "./world-texts";

/** What the server says is new. Of what is not found nothing is told, not even that. */
const newSinceOf = ({ state, newSince }: WorldWatch) =>
  state === "nothing_found" ? null : newSince;

/** `led`: the watch a notice leads to, whose news are shown at once. `always`: also while
 *  there are none. */
export function MyWatches({ led, always }: { led?: string; always: boolean }) {
  const t = useT();
  const { lang } = useLang();
  const id = useId();
  const query = useWorldWatches();
  const change = useChangeWatch();
  const { confirm, ConfirmDialog } = useConfirm();
  const [open, setOpen] = useState(led !== undefined);
  // Each opening of a notice leads here anew, also where the address stays the same.
  const { noticeOpened } = useLocation().state;
  const [leading, setLeading] = useState({ led, noticeOpened, times: 0 });
  if (led !== leading.led || (noticeOpened && noticeOpened !== leading.noticeOpened)) {
    setLeading({ led, noticeOpened, times: leading.times + 1 });
    setOpen(led !== undefined);
  }
  // Where the focus goes when the row it was in is gone.
  const button = useRef<HTMLButtonElement>(null);
  const watches = query.data;
  const news = watches?.filter((one) => newSinceOf(one) !== null).length ?? 0;
  const heldUp = heldUpText(query, t);
  const { mutate: lookedAt } = useWatchLookedAt();
  // Ended, or never theirs: which of the two is not said. Nothing more can be seen of it.
  const isMissing =
    led !== undefined &&
    query.isSuccess &&
    !query.isFetching &&
    !watches?.some((one) => one.id === led);
  // Once: the list is read anew after it.
  const missed = useRef<number | null>(null);
  useEffect(() => {
    if (!isMissing || led === undefined || missed.current === leading.times) return;
    missed.current = leading.times;
    lookedAt(led);
  }, [isMissing, led, leading.times, lookedAt]);
  const Arrow = open ? ChevronDown : ChevronRight;

  const isRefused = query.error instanceof ApiError && query.error.status === 403;
  if (!always && !watches?.length && (isRefused || !query.isError) && !isMissing) return null;

  const tell = (error: unknown) => {
    // It is gone, as was asked.
    if (error instanceof ApiError && error.status === 404) return;
    toast.error(problemText(null, t));
  };
  const end = async (watch: WorldWatch) => {
    const yes = await confirm({
      title: t("End this watch?", "Diese Beobachtung beenden?"),
      description: watch.agent
        ? t(
            "It then no longer starts the agent, and is gone from here.",
            "Sie startet den Agenten dann nicht mehr und steht nicht mehr hier.",
          )
        : t(
            "You are then no longer told, and what it has found is gone from here.",
            "Du bekommst dann nicht mehr Bescheid, und was sie gefunden hat, steht nicht mehr hier.",
          ),
      confirmLabel: t("End", "Beenden"),
      cancelLabel: t("Cancel", "Abbrechen"),
    });
    if (!yes) return;
    try {
      await change.mutateAsync({ id: watch.id, change: "end" });
      button.current?.focus({ preventScroll: true });
    } catch (error) {
      tell(error);
    }
  };

  return (
    <section aria-label={t("My watches", "Meine Beobachtungen")}>
      <Panel className="space-y-3 p-4">
        <h3 className="text-sm font-semibold">
          <button
            ref={button}
            type="button"
            aria-expanded={open}
            aria-controls={id}
            onClick={() => setOpen(!open)}
            className="flex w-full flex-wrap items-center gap-x-1.5 gap-y-1 text-left"
          >
            <Arrow className="size-4 shrink-0 text-muted-foreground" aria-hidden />
            {t("My watches", "Meine Beobachtungen")}
            {news > 0 && (
              <span className="text-xs font-medium text-primary">
                {" "}
                {fill(t("{n} with something new", "{n} mit Neuem"), {
                  n: formatCount(news, lang),
                })}
              </span>
            )}
          </button>
        </h3>
        <div id={id} hidden={!open} className="space-y-3">
          {open && (
            <>
              {isMissing && (
                <p role="status" className="text-sm">
                  {t(
                    "This watch is not among yours any more.",
                    "Diese Beobachtung ist nicht mehr unter deinen.",
                  )}
                </p>
              )}
              {watches && watches.length > 0 && (
                <ul className={LIST}>
                  {watches.map((one) => (
                    <Watch
                      key={one.id === led ? `${one.id} ${leading.times}` : one.id}
                      watch={one}
                      isLed={one.id === led}
                      isChanging={change.isPending}
                      onEnd={() => void end(one)}
                      onNoOwnLogin={() =>
                        change.mutate({ id: one.id, change: "no-own-login" }, { onError: tell })
                      }
                    />
                  ))}
                </ul>
              )}
              {watches?.length === 0 && (
                <Note>
                  {t(
                    "You are not watching anything yet. Open an entry or choose a list, then press “Watch”.",
                    "Du beobachtest noch nichts. Öffne einen Eintrag oder wähle eine Liste und drück auf „Beobachten“.",
                  )}
                </Note>
              )}
              {query.isError && !query.isFetching ? (
                <LoadFailed outdated={!!watches} onRetry={() => void query.refetch()} />
              ) : (
                !watches && <LoadingLine text={heldUp ?? undefined} />
              )}
            </>
          )}
        </div>
      </Panel>
      {ConfirmDialog}
    </section>
  );
}

function Watch({
  watch,
  isLed,
  isChanging,
  onEnd,
  onNoOwnLogin,
}: {
  watch: WorldWatch;
  isLed: boolean;
  isChanging: boolean;
  onEnd: () => void;
  onNoOwnLogin: () => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const id = useId();
  const { on, state, agent, link } = watch;
  const isFound = state !== "nothing_found";
  const hasNews = isFound && agent === null;
  const [open, setOpen] = useState(isLed && hasNews);
  // The notice that led here is gone, and the focus with it.
  const title = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    if (isLed && document.activeElement === document.body) title.current?.focus();
  }, [isLed]);
  const since = newSinceOf(watch);
  // Where there are no news to unfold, all there is to say stands here.
  const isSaid = !hasNews && watch.newSince !== null;
  const { mutate: lookedAt } = useWatchLookedAt();
  useEffect(() => {
    if (isSaid) lookedAt(watch.id);
  }, [isSaid, lookedAt, watch.id]);
  return (
    <li className="space-y-1 py-3 first:pt-0 last:pb-0">
      <p
        ref={title}
        id={`${id}-title`}
        tabIndex={-1}
        className="text-sm font-medium outline-none [overflow-wrap:anywhere]"
      >
        {watch.name && <>{watch.name}: </>}
        {!isFound ? (
          nothingText(t)
        ) : on.record ? (
          <Link
            to="/overview/$refId"
            params={{ refId: on.record.refId }}
            className="underline-offset-2 transition hover:text-primary hover:underline"
          >
            {on.record.name}
          </Link>
        ) : (
          on.listKind && listText(on.listKind, watch.openOnly, t)
        )}
      </p>
      <div className="space-y-0.5 text-xs text-muted-foreground [overflow-wrap:anywhere]">
        {state === "ended" && <p>{t("Ended", "Beendet")}</p>}
        {isFound && <p>{whenText(watch, t)}</p>}
        {isFound && link && <p>{linkText(link, t)}</p>}
        {agent && (
          <p>
            {t("Starts:", "Startet:")}{" "}
            {agent.name === null ? (
              t("an agent you can no longer see", "einen Agenten, den du nicht mehr sehen kannst")
            ) : (
              <Link
                to="/agents/$id"
                params={{ id: agent.id }}
                className="underline underline-offset-2 transition hover:text-foreground"
              >
                {agent.name}
              </Link>
            )}
          </p>
        )}
        {isFound && watch.agentRests && <p>{restsText(watch.agentRests, t)}</p>}
        {isFound && watch.agentFinds === false && (
          <p>
            {t(
              "The agent finds nothing on this that it may see, so it is not started.",
              "Der Agent findet dazu nichts, das er sehen darf, und wird deshalb nicht gestartet.",
            )}
          </p>
        )}
        {since !== null && (
          <p className="font-medium text-primary">
            {fill(t("Something new since {when}", "Neues seit {when}"), {
              when: formatWhen(since, lang),
            })}
          </p>
        )}
        {watch.ownLogin && isFound && (
          <p>
            {t(
              "Your own login may be used for this while you are away.",
              "Dein eigener Zugang darf dafür genutzt werden, während du weg bist.",
            )}
          </p>
        )}
        {watch.ownLogin && watch.ownLoginRefused && isFound && (
          <p>
            {t(
              "A system did not accept your own login. Until that is settled you are not told what only it shows.",
              "Ein System hat deinen eigenen Zugang nicht angenommen. Bis das geklärt ist, erfährst du nicht, was nur er zeigt.",
            )}{" "}
            <Link
              to="/connections"
              className="underline underline-offset-2 transition hover:text-foreground"
            >
              {t(
                "Test it again or renew it under Connections",
                "Unter Verbindungen erneut testen oder erneuern",
              )}
            </Link>
          </p>
        )}
      </div>
      <div className="flex flex-wrap gap-2 pt-1">
        {hasNews && (
          <button
            type="button"
            aria-expanded={open}
            aria-describedby={`${id}-title`}
            onClick={() => setOpen(!open)}
            className={BUTTON}
          >
            {t("What happened", "Was passiert ist")}
          </button>
        )}
        {watch.ownLogin && isFound && (
          <button
            type="button"
            aria-disabled={isChanging}
            aria-describedby={`${id}-title`}
            onClick={() => !isChanging && onNoOwnLogin()}
            className={BUTTON}
          >
            {t("No longer allow", "Nicht mehr erlauben")}
          </button>
        )}
        <button
          type="button"
          aria-disabled={isChanging}
          aria-describedby={`${id}-title`}
          onClick={() => !isChanging && onEnd()}
          className={BUTTON}
        >
          {t("End", "Beenden")}
        </button>
      </div>
      {open && hasNews && <News watch={watch} />}
    </li>
  );
}

function News({ watch }: { watch: WorldWatch }) {
  const t = useT();
  const query = useWatchNews(watch.id);
  const { mutate: lookedAt } = useWatchLookedAt();
  const { list, leaving } = useFocusAfterMore<HTMLOListElement>();
  const pages = query.data?.pages;
  const lines = pages?.flatMap((page) => page.lines) ?? [];
  const silent = [...new Set(pages?.flatMap((page) => page.silent))].sort();
  const heldUp = heldUpText(query, t);

  // The notice whose news were read since it came.
  const { newSince, id } = watch;
  const { refetch } = query;
  const [readFor, setReadFor] = useState<string | null>(null);
  const isFirst = useRef(true);
  useEffect(() => {
    // What is being read as this unfolds is read after it came, anything later is not.
    const cancelRefetch = !isFirst.current;
    isFirst.current = false;
    if (newSince === null) return;
    let isCurrent = true;
    void refetch({ cancelRefetch }).then(() => isCurrent && setReadFor(newSince));
    return () => {
      isCurrent = false;
    };
  }, [newSince, refetch]);
  // Seen are news that stand here. A silent system does not change that: while the notice is
  // unread there is no other. With nothing here they are still to come.
  const isShown =
    newSince !== null &&
    readFor === newSince &&
    query.isSuccess &&
    !query.isFetching &&
    (silent.length === 0 || lines.length > 0);
  const told = useRef<string | null>(null);
  useEffect(() => {
    if (!isShown || told.current === newSince) return;
    told.current = newSince;
    lookedAt(id);
  }, [isShown, newSince, id, lookedAt]);
  const failed = query.isError && !query.isFetching;

  return (
    <div className="space-y-2 pt-2">
      {lines.length > 0 && (
        <ol ref={list} className={LIST}>
          {lines.map((line, at) => (
            <Line key={at} line={line} own={false} named />
          ))}
        </ol>
      )}
      {failed ? (
        <LoadFailed
          outdated={lines.length > 0 && !query.isFetchNextPageError}
          onRetry={() =>
            void (query.isFetchNextPageError ? query.fetchNextPage() : query.refetch())
          }
        />
      ) : !pages ? (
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
      {pages && !failed && silent.length === 0 && lines.length === 0 && !query.hasNextPage && (
        <Note>
          {t(
            "Nothing to show. The newest stands here, for up to 30 days.",
            "Nichts zu zeigen. Hier steht das Neueste, bis zu 30 Tage lang.",
          )}
        </Note>
      )}
      {silent.length > 0 && (
        <div className="space-y-1.5">
          <Note>{silentText(silent, t)}</Note>
          <button
            type="button"
            aria-disabled={query.isFetching}
            onClick={() => !query.isFetching && void query.refetch()}
            className={BUTTON}
          >
            {t("Try again", "Erneut versuchen")}
          </button>
        </div>
      )}
      {pages?.some((page) => page.byOwnLogin) && <Note>{ownLoginText(t)}</Note>}
    </div>
  );
}

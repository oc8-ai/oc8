// The company overview: find a customer, a project or a ticket and open it.
// Without a word it lists one kind, the last changed first; with one it
// searches, the best fit first.
import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link } from "@tanstack/react-router";
import { Search } from "lucide-react";

import { Panel } from "@/components/app-shell";
import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { useGovernance, useMay } from "@/lib/governance-hooks";
import { useAuth } from "@/lib/hooks";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import { useDebouncedValue } from "@/lib/use-debounced-value";
import { cn } from "@/lib/utils";
import { useWorldSources } from "@/lib/world-api";
import {
  hitsOf,
  isWaiting,
  useWorldSearch,
  useWorldState,
  useWorldThings,
  type WorldHit,
} from "@/lib/world-map-api";
import { LONGEST_WORD, TYPING_MS, wordOf, type OverviewSearch } from "./overview-search";
import {
  canBeOpen,
  formatDay,
  inOrder,
  kindName,
  kindsLabel,
  nothingText,
  ownLoginText,
  silentText,
  waitingText,
} from "./world-texts";

type Change = (to: (now: OverviewSearch) => OverviewSearch) => void;

export function OverviewPage({ search, onChange }: { search: OverviewSearch; onChange: Change }) {
  const governance = useGovernance();
  const me = useAuth();
  const may = useMay();
  const state = useWorldState();

  const failed = [governance, me, state].find((one) => one.isError && !one.data);
  if (failed) {
    return (
      <Notice>
        <LoadFailed onRetry={() => void failed.refetch()} />
      </Notice>
    );
  }
  if (governance.data && !may("world:view")) return <NothingVisible />;
  if (!governance.data || !state.data) {
    return (
      <Notice>
        <LoadingLine />
      </Notice>
    );
  }
  if (!state.data.on) return may("world:manage") ? <NotOn /> : <NothingVisible />;
  return <Things kinds={inOrder(state.data.kinds)} search={search} onChange={onChange} />;
}

function Notice({ children }: { children: ReactNode }) {
  return <Panel className="space-y-2 p-6">{children}</Panel>;
}

/** Says the same whether there is a map or not. */
function NothingVisible() {
  const t = useT();
  return (
    <Notice>
      <p className="text-sm">{nothingText(t)}</p>
      <p className="text-sm text-muted-foreground">
        {t(
          "An administrator can release data to your department. If you have your own login to a system, add it under Connections.",
          "Wer oc8 verwaltet, kann deiner Abteilung Daten freigeben. Hast du einen eigenen Zugang zu einem System, füge ihn unter Verbindungen hinzu.",
        )}
      </p>
    </Notice>
  );
}

/** For who may switch it on. It may be on and only show them nothing. */
function NotOn() {
  const t = useT();
  const sources = useWorldSources();
  if (sources.data?.length) return <NothingVisible />;
  if (!sources.data) {
    return (
      <Notice>
        {sources.isError ? <LoadFailed onRetry={() => void sources.refetch()} /> : <LoadingLine />}
      </Notice>
    );
  }
  return (
    <Notice>
      <p className="text-sm">
        {t(
          "The company overview is not switched on yet.",
          "Die Firmenübersicht ist noch nicht eingeschaltet.",
        )}
      </p>
      <p className="text-sm text-muted-foreground">
        {t(
          "It brings customers, projects and tickets from your systems together in one place. Choose under Connections which systems belong in it.",
          "Sie bringt Kunden, Projekte und Tickets aus deinen Systemen an einem Ort zusammen. Wähle unter Verbindungen, welche Systeme dazugehören.",
        )}
      </p>
      <Link
        to="/connections"
        search={{ tab: "organisation" }}
        className="inline-flex rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground transition hover:opacity-90"
      >
        {t("Go to Connections", "Zu den Verbindungen")}
      </Link>
    </Notice>
  );
}

function Things({
  kinds,
  search,
  onChange,
}: {
  kinds: string[];
  search: OverviewSearch;
  onChange: Change;
}) {
  const t = useT();
  const word = search.q;
  const chosen = search.kind && kinds.includes(search.kind) ? search.kind : undefined;
  const kind = chosen ?? (word ? undefined : kinds[0]);
  // Of a kind that is never open the switch would only empty the list.
  const switchable = kind === undefined || canBeOpen(kind);
  const onlyOpen = switchable && search.open === true;

  return (
    <div className="space-y-4">
      <Panel className="space-y-3 p-4">
        <SearchBox word={word} onWord={(q) => onChange((now) => ({ ...now, q }))} />
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <div role="group" aria-label={t("Kind", "Art")} className="flex flex-wrap gap-1.5">
            {word && (
              <Chip
                on={kind === undefined}
                onClick={() => onChange((now) => ({ ...now, kind: undefined }))}
              >
                {t("All", "Alle")}
              </Chip>
            )}
            {kinds.map((one) => (
              <Chip
                key={one}
                on={kind === one}
                onClick={() => onChange((now) => ({ ...now, kind: one }))}
              >
                {kindsLabel(one, t)}
              </Chip>
            ))}
          </div>
          {switchable && (
            <Chip
              on={onlyOpen}
              onClick={() => onChange((now) => ({ ...now, open: onlyOpen ? undefined : true }))}
            >
              {t("Only open", "Nur offene")}
            </Chip>
          )}
        </div>
      </Panel>
      {word ? (
        <Found word={word} kind={kind} onlyOpen={onlyOpen} />
      ) : (
        kind !== undefined && <Listed kind={kind} onlyOpen={onlyOpen} />
      )}
    </div>
  );
}

function SearchBox({
  word,
  onWord,
}: {
  word: string | undefined;
  onWord: (word: string | undefined) => void;
}) {
  const t = useT();
  const [typed, setTyped] = useState(word ?? "");
  const settled = useDebouncedValue(typed, TYPING_MS);
  // What this box last put into the address. Anything else there came from
  // outside (the menu, a step back) and belongs into the box.
  const sent = useRef(word);

  const send = (text: string) => {
    const next = wordOf(text);
    if (next === sent.current) return;
    sent.current = next;
    onWord(next);
  };
  useEffect(() => {
    send(settled);
    // Only when typing has stopped.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settled]);
  useEffect(() => {
    if (word === sent.current) return;
    sent.current = word;
    setTyped(word ?? "");
  }, [word]);

  return (
    <form
      role="search"
      className="relative"
      onSubmit={(event) => {
        event.preventDefault();
        send(typed);
      }}
    >
      <Search
        className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground"
        aria-hidden
      />
      <input
        type="search"
        enterKeyHint="search"
        autoComplete="off"
        maxLength={LONGEST_WORD}
        value={typed}
        onChange={(event) => setTyped(event.target.value)}
        aria-label={t("Search the company overview", "In der Firmenübersicht suchen")}
        placeholder={t("Name, email or VAT number", "Name, E-Mail oder USt-IdNr.")}
        className="w-full rounded-md border border-border bg-background/40 py-2 pl-9 pr-3 text-sm"
      />
    </form>
  );
}

function Chip({
  on,
  onClick,
  children,
}: {
  on: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      aria-pressed={on}
      onClick={onClick}
      className={cn(
        "min-h-9 rounded-full border px-3 py-1 text-xs font-medium transition md:min-h-0",
        on
          ? "border-primary/50 bg-primary/15 text-primary"
          : "border-border text-muted-foreground hover:text-foreground",
      )}
    >
      {children}
    </button>
  );
}

function Listed({ kind, onlyOpen }: { kind: string; onlyOpen: boolean }) {
  const t = useT();
  const query = useWorldThings(kind, onlyOpen);
  const pages = query.data?.pages ?? [];
  const ended = !query.hasNextPage;
  return (
    <Hits
      query={query}
      hits={query.data && hitsOf(query.data)}
      silent={[...new Set(pages.flatMap((page) => page.silent))].sort()}
      byOwnLogin={pages.some((page) => page.byOwnLogin)}
      more={
        ended && pages.at(-1)?.more
          ? t(
              "There is more in the system than is shown here. Search for it.",
              "Im System gibt es mehr, als hier steht. Such danach.",
            )
          : null
      }
      ended={ended}
      paged={pages.length > 1}
    >
      {query.isFetchNextPageError && !query.isFetching ? (
        <LoadFailed onRetry={() => void query.fetchNextPage()} />
      ) : (
        !ended && (
          <button
            type="button"
            onClick={() => void query.fetchNextPage()}
            disabled={query.isFetching}
            className="rounded-md border border-border bg-panel px-3 py-1.5 text-sm text-muted-foreground transition hover:text-foreground disabled:opacity-50"
          >
            {query.isFetchingNextPage ? t("Loading…", "Lädt…") : t("Load more", "Mehr laden")}
          </button>
        )
      )}
    </Hits>
  );
}

function Found({
  word,
  kind,
  onlyOpen,
}: {
  word: string;
  kind: string | undefined;
  onlyOpen: boolean;
}) {
  const t = useT();
  const query = useWorldSearch(word, { kind });
  const { data } = query;
  return (
    <Hits
      query={query}
      // The search itself knows no "only open".
      hits={data?.hits.filter((hit) => !onlyOpen || hit.record.isOpen === true)}
      silent={data?.silent ?? []}
      byOwnLogin={data?.byOwnLogin ?? false}
      more={
        data?.more
          ? t(
              "There is more than is shown here. Type more of the name.",
              "Es gibt mehr, als hier steht. Schreib mehr vom Namen.",
            )
          : null
      }
      ended
      withKind
    />
  );
}

function Hits({
  query,
  hits,
  silent,
  byOwnLogin,
  more,
  ended,
  paged = false,
  withKind = false,
  children,
}: {
  query: { isFetching: boolean; failureReason: unknown; isError: boolean; refetch: () => unknown };
  /** undefined: not known yet. */
  hits: WorldHit[] | undefined;
  silent: string[];
  byOwnLogin: boolean;
  /** Said when not everything there is can be reached here. */
  more: string | null;
  ended: boolean;
  /** Something was loaded after the first page. */
  paged?: boolean;
  withKind?: boolean;
  /** The way to the next page. */
  children?: ReactNode;
}) {
  const t = useT();
  const waiting = isWaiting(query);
  if (!hits) {
    return (
      <Notice>
        {query.isError && !query.isFetching ? (
          <LoadFailed onRetry={() => void query.refetch()} />
        ) : (
          <LoadingLine text={waiting ? waitingText(t) : undefined} />
        )}
      </Notice>
    );
  }
  const notes: string[] = [];
  if (silent.length > 0) notes.push(silentText(silent, t));
  if (more) notes.push(more);
  else if (byOwnLogin) notes.push(ownLoginText(t));
  // Else a last page without anything looks as if the button had done nothing.
  if (ended && paged && notes.length === 0) notes.push(t("That is everything.", "Das ist alles."));
  if (waiting) notes.push(waitingText(t));
  return (
    <div className="space-y-3">
      {hits.length > 0 ? (
        <Panel className="overflow-hidden">
          <ul className="divide-y divide-border/60">
            {hits.map((hit) => (
              <Row key={hit.record.refId} hit={hit} withKind={withKind} />
            ))}
          </ul>
        </Panel>
      ) : (
        ended && (
          <Notice>
            <p className="text-sm">{nothingText(t)}</p>
          </Notice>
        )
      )}
      {children && <div className="flex justify-center">{children}</div>}
      <p role="status" className="px-1 text-xs text-muted-foreground">
        {notes.join(" ")}
      </p>
    </div>
  );
}

function Row({ hit, withKind }: { hit: WorldHit; withKind: boolean }) {
  const t = useT();
  const { lang } = useLang();
  const { record, systems } = hit;
  const about: string[] = [];
  if (withKind) about.push(kindName(record.kind, t));
  if (record.statusLabel) {
    about.push(resolveTranslation(record.statusLabel, record.statusLabelTranslations, lang));
  }
  // Once it is closed, the day says nothing any more.
  if (record.dueOn && record.isOpen !== false) {
    about.push(`${t("Due", "Fällig")} ${formatDay(record.dueOn, lang)}`);
  }
  if (record.archived) about.push(t("Archived", "Archiviert"));
  return (
    <li>
      <Link
        to={`/overview/${record.refId}` as string}
        className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 px-4 py-3 transition hover:bg-primary/5"
      >
        <span className="min-w-0 flex-1 basis-60">
          <span className="block font-medium [overflow-wrap:anywhere]">{record.name}</span>
          {about.length > 0 && (
            <span className="block text-xs text-muted-foreground [overflow-wrap:anywhere]">
              {about.join(" · ")}
            </span>
          )}
        </span>
        <span className="min-w-0 text-xs text-muted-foreground [overflow-wrap:anywhere]">
          {systems.join(" · ")} · {formatDay(record.changedAt, lang)}
        </span>
      </Link>
    </li>
  );
}

// The company overview: find a customer, a project or a ticket and open it.
// Without a word it lists one kind, the last changed first; with one it
// searches, the best fit first.
import type { ReactNode } from "react";
import { Link } from "@tanstack/react-router";

import { Panel } from "@/components/app-shell";
import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { useLang, useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import {
  hitsOf,
  isWaiting,
  openOnly,
  useWorldSearch,
  useWorldThings,
  type WorldHit,
} from "@/lib/world-map-api";
import { Notice, OverviewGate } from "./overview-gate";
import type { OverviewSearch } from "./overview-search";
import { SearchBox } from "./search-box";
import { useStanding } from "./thing-parts";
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
  return (
    <OverviewGate>
      {(state) => <Things kinds={inOrder(state.kinds)} search={search} onChange={onChange} />}
    </OverviewGate>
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
      hits={data && (onlyOpen ? openOnly(data.hits) : data.hits)}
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
  const standing = useStanding();
  const about = [...(withKind ? [kindName(record.kind, t)] : []), ...standing(record)];
  return (
    <li>
      <Link
        to="/overview/$refId"
        params={{ refId: record.refId }}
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

// The company overview: find a customer, a project or a ticket and open it.
// Without a word it lists one kind, the last changed first; with one it
// searches, the best fit first.
import { useEffect, useState, type ReactNode, type Ref } from "react";
import { Link } from "@tanstack/react-router";
import { Eye, Lock } from "lucide-react";

import { Panel } from "@/components/app-shell";
import { DirectoryLink } from "@/components/directory/directory-link";
import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { fill } from "@/components/connections/texts";
import { Button } from "@/components/ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useMay } from "@/lib/governance-hooks";
import { useLang, useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import {
  hitsOf,
  useWorldSearch,
  useWorldThings,
  type WorldHit,
  type WorldState,
} from "@/lib/world-map-api";
import { LoadMore, useFocusAfterMore } from "./load-more";
import { MyWatches } from "./my-watches";
import { NotOn, Notice, OverviewGate } from "./overview-gate";
import type { OverviewSearch, OverviewTab } from "./overview-search";
import { OwnDay } from "./own-day";
import { SearchBox } from "./search-box";
import { useStanding } from "./thing-parts";
import { useReturnFocus } from "./return-focus";
import { SharedByMe } from "./shared-by-me";
import { WatchDialog } from "./watch-dialog";
import {
  formatCount,
  formatDay,
  heldUpText,
  inOrder,
  kindName,
  kindsLabel,
  nothingText,
  ownLoginText,
  silentText,
} from "./world-texts";

/** What there is to say about the list, told in a place that is always there:
 *  a screen reader announces only what changes in one it knows. */
interface Said {
  shown: number;
  /** All that can be reached was looked at. */
  ended: boolean;
  notes: string;
}
type Say = (said: Said | null) => void;

type Change = (to: (now: OverviewSearch) => OverviewSearch) => void;

export function OverviewPage({ search, onChange }: { search: OverviewSearch; onChange: Change }) {
  return (
    <>
      <DirectoryLink />
      <OverviewGate
        left={
          <div className="mt-4 space-y-4 empty:hidden">
            <MyWatches led={search.watch} always={false} />
            <SharedByMe always={false} />
          </div>
        }
      >
        {(state) => <Overview state={state} search={search} onChange={onChange} />}
      </OverviewGate>
    </>
  );
}

function Overview({
  state,
  search,
  onChange,
}: {
  state: WorldState;
  search: OverviewSearch;
  onChange: Change;
}) {
  const t = useT();
  const may = useMay();
  const company = state.on ? (
    <Things
      kinds={inOrder(state.kinds)}
      openKinds={state.openKinds}
      search={search}
      onChange={onChange}
    />
  ) : (
    may("world:view") && may("world:manage") && <NotOn />
  );
  const watches = !state.on && <MyWatches led={search.watch} always={false} />;
  if (!state.own) {
    return (
      <div className="space-y-4">
        {company}
        {/* Their account is gone, what they shared is not. */}
        <SharedByMe always={false} />
      </div>
    );
  }
  if (!company) {
    return (
      <div className="space-y-4">
        {watches}
        <OwnDay />
      </div>
    );
  }
  return (
    <Tabs
      // A notice leads to the watches, which stand there.
      value={search.tab ?? (state.on || search.watch ? "company" : "mine")}
      onValueChange={(tab) => onChange((now) => ({ ...now, tab: tab as OverviewTab }))}
    >
      <TabsList aria-label={t("Company overview", "Firmenübersicht")}>
        <TabsTrigger value="company">{t("Company", "Firma")}</TabsTrigger>
        <TabsTrigger value="mine" className="gap-1.5">
          <Lock className="size-3.5" aria-hidden />
          {t("My day", "Mein Tag")}
        </TabsTrigger>
      </TabsList>
      <TabsContent value="company" className="mt-4 space-y-4">
        {company}
        {watches}
      </TabsContent>
      <TabsContent value="mine" className="mt-4">
        <OwnDay />
      </TabsContent>
    </Tabs>
  );
}

function Things({
  kinds,
  openKinds,
  search,
  onChange,
}: {
  kinds: string[];
  openKinds: string[];
  search: OverviewSearch;
  onChange: Change;
}) {
  const t = useT();
  const word = search.q;
  const chosen = search.kind && kinds.includes(search.kind) ? search.kind : undefined;
  const kind = chosen ?? (word ? undefined : kinds[0]);
  // Of a kind that is never open the switch would only empty the list.
  const switchable = kind === undefined || openKinds.includes(kind);
  const onlyOpen = switchable && search.open === true;
  const [said, say] = useState<Said | null>(null);
  const [watching, setWatching] = useState(false);
  // As it was when the button was pressed: the form never turns into one for another list.
  const [watched, setWatched] = useState<{ listKind: string; openOnly: boolean } | null>(null);
  const { openedBy, onCloseAutoFocus } = useReturnFocus();
  // Only what a list holds can be watched, not what a word finds.
  const listed = word ? undefined : kind;

  return (
    <div className="space-y-4">
      <MyWatches led={search.watch} always />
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
          {listed !== undefined && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={(event) => {
                openedBy(event.currentTarget);
                setWatched({ listKind: listed, openOnly: onlyOpen });
                setWatching(true);
              }}
            >
              <Eye aria-hidden />
              {t("Watch this list", "Diese Liste beobachten")}
            </Button>
          )}
        </div>
      </Panel>
      {word ? (
        <Found word={word} kind={kind} onlyOpen={onlyOpen} say={say} />
      ) : (
        kind !== undefined && <Listed kind={kind} onlyOpen={onlyOpen} say={say} />
      )}
      <Results said={said} />
      {watched && (
        <WatchDialog
          key={`${watched.listKind} ${watched.openOnly}`}
          target={{ on: "list", ...watched }}
          isGone={
            !kinds.includes(watched.listKind) ||
            (watched.openOnly && !openKinds.includes(watched.listKind))
          }
          open={watching}
          onOpenChange={setWatching}
          onCloseAutoFocus={onCloseAutoFocus}
        />
      )}
    </div>
  );
}

function Results({ said }: { said: Said | null }) {
  const t = useT();
  const { lang } = useLang();
  return (
    <div role="status" data-results className="space-y-3">
      {said && said.shown > 0 && (
        <p className="sr-only">
          {fill(t("{n} shown", "{n} angezeigt"), { n: formatCount(said.shown, lang) })}
        </p>
      )}
      {said && said.shown === 0 && said.ended && (
        <Notice>
          <p className="text-sm">{nothingText(t)}</p>
        </Notice>
      )}
      {said?.notes && <p className="px-1 text-xs text-muted-foreground">{said.notes}</p>}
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

function Listed({ kind, onlyOpen, say }: { kind: string; onlyOpen: boolean; say: Say }) {
  const t = useT();
  const query = useWorldThings(kind, onlyOpen);
  const pages = query.data?.pages ?? [];
  const ended = !query.hasNextPage;
  const { list, leaving } = useFocusAfterMore<HTMLUListElement>();
  return (
    <Hits
      say={say}
      list={list}
      query={query}
      hits={query.data && hitsOf(query.data)}
      silent={[...new Set(pages.flatMap((page) => page.silent))].sort()}
      byOwnLogin={pages.some((page) => page.byOwnLogin)}
      more={
        ended && pages.at(-1)?.more
          ? t(
              "There may be more in the system than is shown here. Search for it.",
              "Im System kann es mehr geben, als hier steht. Such danach.",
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
          <LoadMore
            loading={query.isFetching}
            onClick={(button) => {
              leaving(button);
              void query.fetchNextPage();
            }}
            className="rounded-md border border-border bg-panel px-3 py-1.5 text-sm text-muted-foreground transition hover:text-foreground"
          />
        )
      )}
    </Hits>
  );
}

function Found({
  word,
  kind,
  onlyOpen,
  say,
}: {
  word: string;
  kind: string | undefined;
  onlyOpen: boolean;
  say: Say;
}) {
  const t = useT();
  const query = useWorldSearch(word, { kind, onlyOpen });
  const { data } = query;
  return (
    <Hits
      say={say}
      query={query}
      hits={data?.hits}
      silent={data?.silent ?? []}
      byOwnLogin={data?.byOwnLogin ?? false}
      more={
        data?.more
          ? t(
              "There may be more than is shown here. Type more of the name.",
              "Es kann mehr geben, als hier steht. Schreib mehr vom Namen.",
            )
          : null
      }
      ended
      withKind
    />
  );
}

function Hits({
  say,
  list,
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
  say: Say;
  list?: Ref<HTMLUListElement>;
  query: {
    isFetching: boolean;
    fetchStatus: string;
    failureReason: unknown;
    isError: boolean;
    refetch: () => unknown;
  };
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
  const heldUp = heldUpText(query, t);
  const notes: string[] = [];
  if (silent.length > 0) notes.push(silentText(silent, t));
  if (more) notes.push(more);
  else if (byOwnLogin) notes.push(ownLoginText(t));
  // Else a last page without anything looks as if the button had done nothing.
  if (ended && paged && notes.length === 0) {
    notes.push(t("There is no more I can show you here.", "Mehr kann ich dir hier nicht zeigen."));
  }
  if (heldUp) notes.push(heldUp);

  const shown = hits?.length;
  const text = notes.join(" ");
  useEffect(() => {
    say(shown === undefined ? null : { shown, ended, notes: text });
  }, [say, shown, ended, text]);
  useEffect(() => () => say(null), [say]);

  if (!hits) {
    return (
      <Notice>
        {query.isError && !query.isFetching ? (
          <LoadFailed onRetry={() => void query.refetch()} />
        ) : (
          <LoadingLine text={heldUp ?? undefined} />
        )}
      </Notice>
    );
  }
  return (
    <>
      {hits.length > 0 && (
        <Panel className="overflow-hidden">
          <ul ref={list} className="divide-y divide-border/60">
            {hits.map((hit) => (
              <Row key={hit.record.refId} hit={hit} withKind={withKind} />
            ))}
          </ul>
        </Panel>
      )}
      {children && <div className="flex justify-center">{children}</div>}
    </>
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

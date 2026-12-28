// The sections of a thing's page that only show: what is open, its details, what
// is linked to it, and its history.
import { useState, type ReactNode } from "react";
import { Link } from "@tanstack/react-router";

import { LoadFailed } from "@/components/data-rights/states";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import {
  useWorldHistory,
  useWorldLinks,
  type WorldCard,
  type WorldLine,
  type WorldRecord,
  type WorldThing,
} from "@/lib/world-map-api";
import { LoadMore, useFocusAfterMore } from "./load-more";
import { BUTTON, CardRow, LIST, Note, Section, SystemLink } from "./thing-parts";
import {
  eventText,
  factText,
  formatDay,
  formatWhen,
  heldUpText,
  kindName,
  kindsLabel,
  silentText,
  valueText,
  waitsText,
} from "./world-texts";

const FEW_LINKS = 5;
const FEW_LINES = 8;

/** What waits for a yes comes first: it waits for a person. */
export function OpenSection({ thing }: { thing: WorldThing }) {
  const t = useT();
  const { lang } = useLang();
  const { waiting } = thing;
  const more = thing.moreOpen || thing.moreWaiting;
  if (waiting.length === 0 && thing.open.length === 0 && !more) return null;
  return (
    <Section title={t("What is open", "Offen")}>
      {waiting.length + thing.open.length > 0 && (
        <ul className={LIST}>
          {waiting.map((one) => (
            <li key={one.approvalId} className="py-2 first:pt-0 last:pb-0">
              <Link
                to="/approvals"
                search={{ approval: one.approvalId }}
                className="block transition hover:text-primary"
              >
                <span className="block text-sm [overflow-wrap:anywhere]">{waitsText(one, t)}</span>
                <span className="block text-xs text-muted-foreground [overflow-wrap:anywhere]">
                  {[
                    t("Waits for approval", "Wartet auf Freigabe"),
                    one.agentName,
                    formatWhen(one.since, lang),
                  ].join(" · ")}
                </span>
              </Link>
            </li>
          ))}
          {thing.open.map((card) => (
            <CardRow key={card.refId} card={card} kind={kindName(card.kind, t)} />
          ))}
        </ul>
      )}
      {thing.moreWaiting && (
        <Note>
          {t(
            "There may be more that waits for approval.",
            "Es kann noch mehr auf Freigabe warten.",
          )}
        </Note>
      )}
      {thing.moreOpen && (
        <Note>{t("There may be more that is open.", "Es kann noch mehr offen sein.")}</Note>
      )}
    </Section>
  );
}

/** Of a thing made of several records each keeps its own: they may differ.
 *  `actions`: what can be done with one of several. */
export function DetailsSection({
  records,
  actions,
}: {
  records: WorldRecord[];
  actions: (record: WorldRecord) => ReactNode;
}) {
  const t = useT();
  const several = records.length > 1;
  if (!several && !records.some((record) => record.facts.length > 0)) return null;
  return (
    <Section title={t("Details", "Details")}>
      <div className="divide-y divide-border/60">
        {records.map((record) => (
          <div
            key={record.refId}
            role="group"
            aria-label={`${record.system} ${record.record}`}
            className="space-y-2 py-3 first:pt-0 last:pb-0"
          >
            {several && (
              <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
                <span className="min-w-0 text-sm font-medium [overflow-wrap:anywhere]">
                  {record.name}
                </span>
                <SystemLink card={record} exact />
              </div>
            )}
            <Facts record={record} />
            {several && actions(record)}
          </div>
        ))}
      </div>
    </Section>
  );
}

function Facts({ record }: { record: WorldRecord }) {
  const t = useT();
  const { lang } = useLang();
  if (record.facts.length === 0) return null;
  return (
    <dl className="space-y-1.5 text-sm">
      {record.facts.map((fact) => (
        <div key={fact.key} className="grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-3">
          <dt className="text-muted-foreground [overflow-wrap:anywhere]">
            {resolveTranslation(fact.label, fact.labelTranslations, lang)}
          </dt>
          <dd className="whitespace-pre-line [overflow-wrap:anywhere]">
            {factText(fact, t, lang) ?? "–"}
          </dd>
        </div>
      ))}
    </dl>
  );
}

const once = (cards: WorldCard[]) => [...new Map(cards.map((card) => [card.refId, card])).values()];

/** The records of a kind that are linked to the thing. */
export function LinkedSection({ thing, kind }: { thing: WorldThing; kind: string }) {
  const t = useT();
  const [all, setAll] = useState(false);
  const { list, leaving } = useFocusAfterMore<HTMLUListElement>();
  const cursor = thing.linkCursors[kind];
  const query = useWorldLinks(thing.refId, kind, cursor ?? "", all && cursor !== undefined);
  const pages = (cursor !== undefined && query.data?.pages) || [];
  const cards = once(
    [...thing.links, ...pages.flatMap((page) => page.links)]
      .map((link) => link.record)
      .filter((card) => card.kind === kind),
  );
  // Its last page says whether the system has more; without one the thing does.
  const more = cursor === undefined ? thing.moreOf.includes(kind) : pages.at(-1)?.more;
  return (
    <Section title={kindsLabel(kind, t)}>
      {cards.length > 0 && (
        <ul ref={list} className={LIST}>
          {(all ? cards : cards.slice(0, FEW_LINKS)).map((card) => (
            <CardRow key={card.refId} card={card} />
          ))}
        </ul>
      )}
      <Rest
        all={all}
        hidden={cards.length > FEW_LINKS || cursor !== undefined}
        onAll={() => setAll(true)}
        leaving={leaving}
        query={cursor === undefined ? null : query}
        silent={pages.flatMap((page) => page.silent)}
        more={more === true}
      />
    </Section>
  );
}

export function HistorySection({ thing }: { thing: WorldThing }) {
  const t = useT();
  const [all, setAll] = useState(false);
  const { list, leaving } = useFocusAfterMore<HTMLOListElement>();
  const cursor = thing.historyCursor;
  const query = useWorldHistory(thing.refId, cursor ?? "", all && cursor !== null);
  const pages = (cursor !== null && query.data?.pages) || [];
  const lines = [...thing.history, ...pages.flatMap((page) => page.lines)];
  if (lines.length === 0) return null;
  const own = new Set(thing.records.map((record) => record.refId));
  return (
    <Section title={t("History", "Verlauf")}>
      <ol ref={list} className={LIST}>
        {(all ? lines : lines.slice(0, FEW_LINES)).map((line, at) => (
          <Line key={at} line={line} own={own.has(line.record.refId)} named={own.size > 1} />
        ))}
      </ol>
      <Rest
        all={all}
        hidden={lines.length > FEW_LINES || cursor !== null}
        onAll={() => setAll(true)}
        leaving={leaving}
        query={cursor === null ? null : query}
        silent={pages.flatMap((page) => page.silent)}
        more={false}
      />
    </Section>
  );
}

/** What comes after the first few: the button to it, and what is not here. */
function Rest({
  all,
  hidden,
  onAll,
  leaving,
  query,
  silent,
  more,
}: {
  all: boolean;
  /** There is something behind the button. */
  hidden: boolean;
  onAll: () => void;
  /** Told of the button that is clicked: it may be gone afterwards. */
  leaving: (button: HTMLElement) => void;
  /** The pages after what the thing came with; null: there are none. */
  query: {
    data: unknown;
    isFetching: boolean;
    fetchStatus: string;
    isError: boolean;
    failureReason: unknown;
    hasNextPage: boolean;
    refetch: () => unknown;
    fetchNextPage: () => unknown;
  } | null;
  silent: string[];
  more: boolean;
}) {
  const t = useT();
  if (!all && hidden) {
    return (
      <button
        type="button"
        onClick={(event) => {
          leaving(event.currentTarget);
          onAll();
        }}
        className={BUTTON}
      >
        {t("Show more", "Mehr zeigen")}
      </button>
    );
  }
  const heldUp = query && heldUpText(query, t);
  const next = () => void (query?.data ? query.fetchNextPage() : query?.refetch());
  const goesOn = query !== null && (query.isFetching || query.hasNextPage);
  return (
    <>
      {query?.isError && !query.isFetching ? (
        <LoadFailed onRetry={next} />
      ) : (
        goesOn && (
          <LoadMore
            loading={query.isFetching}
            onClick={(button) => {
              leaving(button);
              next();
            }}
            className={BUTTON}
          />
        )
      )}
      {heldUp && <Note>{heldUp}</Note>}
      {silent.length > 0 && <Note>{silentText([...new Set(silent)].sort(), t)}</Note>}
      {more && !goesOn && (
        <Note>{t("There may be more in the system.", "Im System kann es noch mehr geben.")}</Note>
      )}
    </>
  );
}

/** `own`: of the thing itself. `named`: it has several records, so which one. */
export function Line({ line, own, named }: { line: WorldLine; own: boolean; named: boolean }) {
  const t = useT();
  const { lang } = useLang();
  const { record } = line;
  const label = (word: string | null, translations: Record<string, string>, value: unknown) =>
    word === null ? valueText(value, t, lang) : resolveTranslation(word, translations, lang);
  const before = label(line.oldLabel, line.oldLabelTranslations, line.old);
  const after = label(line.newLabel, line.newLabelTranslations, line.new);
  const field =
    line.what !== "status_changed" && line.fieldLabel
      ? `${resolveTranslation(line.fieldLabel, line.fieldLabelTranslations, lang)}: `
      : "";
  const who = [line.agent, line.person].filter(Boolean).join(", ");
  return (
    <li className="space-y-0.5 py-2 text-sm first:pt-0 last:pb-0">
      <div className="flex items-baseline justify-between gap-3">
        <span className="min-w-0 [overflow-wrap:anywhere]">
          {eventText(line.what, t)}
          {after !== null && (
            <span className="text-muted-foreground">
              {" "}
              {field}
              {before === null ? after : `${before} → ${after}`}
            </span>
          )}
        </span>
        <time
          dateTime={line.at}
          title={formatWhen(line.at, lang)}
          className="shrink-0 text-xs text-muted-foreground"
        >
          {formatDay(line.at, lang)}
        </time>
      </div>
      {line.reason && (
        <p className="whitespace-pre-line text-xs [overflow-wrap:anywhere]">{line.reason}</p>
      )}
      {line.outcome === "not_done" && (
        <p className="text-xs">{t("It was not carried out.", "Es wurde nicht ausgeführt.")}</p>
      )}
      <div className="flex flex-wrap items-baseline gap-x-2 text-xs text-muted-foreground">
        {who && <span className="[overflow-wrap:anywhere]">{who}</span>}
        {!own ? (
          <Link
            to="/overview/$refId"
            params={{ refId: record.refId }}
            className="underline-offset-2 [overflow-wrap:anywhere] hover:text-foreground hover:underline"
          >
            {kindName(record.kind, t)}: {record.name}
          </Link>
        ) : (
          named && <span className="[overflow-wrap:anywhere]">{record.name}</span>
        )}
        <SystemLink card={record} />
      </div>
    </li>
  );
}

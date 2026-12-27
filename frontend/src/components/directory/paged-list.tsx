// A list that can be searched and loaded further, as both lists of "Who's who" are.
import type { ReactNode } from "react";

import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { LoadMore, useFocusAfterMore } from "@/components/world/load-more";
import { SearchBox } from "@/components/world/search-box";
import { BUTTON, Note } from "@/components/world/thing-parts";
import { formatCount, heldUpText } from "@/components/world/world-texts";
import { fill } from "@/components/connections/texts";
import { useLang, useT } from "@/lib/i18n";
import type { useColleagues, useDirectoryEntries } from "@/lib/directory-api";

type Paged = ReturnType<typeof useColleagues> | ReturnType<typeof useDirectoryEntries>;

/** The word is not in the address: it may name somebody, and no page lies behind a row to
 *  come back from. `empty`: said when there is nobody at all. */
export function PagedList({
  word,
  onWord,
  label,
  query,
  empty,
  focus,
  children,
}: {
  word: string | undefined;
  onWord: (word: string | undefined) => void;
  /** Of the search. */
  label: string;
  query: Omit<Paged, "items"> & { items: unknown[] | undefined };
  empty: string;
  focus: ReturnType<typeof useFocusAfterMore<HTMLUListElement>>;
  /** The rows. */
  children: ReactNode;
}) {
  const t = useT();
  const { lang } = useLang();
  const { items, isFetching, isError, hasNextPage, isFetchNextPageError } = query;
  const heldUp = heldUpText(query, t);
  const failed = isError && !isFetching;
  const again = () => void (isFetchNextPageError ? query.fetchNextPage() : query.refetch());
  return (
    <div className="space-y-3">
      <SearchBox word={word} onWord={onWord} label={label} placeholder={t("Name", "Name")} />
      {items && items.length > 0 && (
        <ul ref={focus.list} className="divide-y divide-border/60 outline-none">
          {children}
        </ul>
      )}
      {/* Always there, so that what changes in it is read out. */}
      <div role="status" className="empty:hidden">
        {items && items.length > 0 && (
          <p className="sr-only">
            {fill(t("{n} shown", "{n} angezeigt"), { n: formatCount(items.length, lang) })}
          </p>
        )}
        {items?.length === 0 && !hasNextPage && !failed && (
          <p className="text-sm text-muted-foreground">
            {word ? t("Nobody found.", "Niemand gefunden.") : empty}
          </p>
        )}
      </div>
      {!items && !failed && <LoadingLine text={heldUp ?? undefined} />}
      {items && heldUp && <Note>{heldUp}</Note>}
      {failed ? (
        <LoadFailed outdated={items !== undefined && !isFetchNextPageError} onRetry={again} />
      ) : (
        hasNextPage && (
          <LoadMore
            loading={isFetching}
            onClick={(button) => {
              focus.leaving(button);
              void query.fetchNextPage();
            }}
            className={BUTTON}
          />
        )
      )}
    </div>
  );
}

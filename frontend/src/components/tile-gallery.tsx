import { ChevronLeft, ChevronRight, Search } from "lucide-react";
import { Fragment, type ReactNode, useEffect, useMemo, useState } from "react";
import { fill } from "@/components/connections/texts";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

/** One choice as a tile: icon, name, a short description and an optional
 *  tag. The one look for every "pick one of these" grid -- the hire wizard's
 *  templates and the new-connection picker. */
export function ChoiceTile({
  selected = false,
  onSelect,
  icon,
  title,
  description,
  tag,
  muted = false,
}: {
  selected?: boolean;
  onSelect: () => void;
  icon: ReactNode;
  title: string;
  description: string;
  tag?: string;
  /** Not usable yet (e.g. installed, not available): drawn quieter. */
  muted?: boolean;
}) {
  return (
    <button
      type="button"
      aria-pressed={selected}
      onClick={onSelect}
      className={cn(
        "flex h-full cursor-pointer flex-col rounded-xl border-2 p-4 text-left transition",
        selected
          ? "border-primary bg-primary/5"
          : "border-border bg-background/30 hover:border-primary/40",
        muted && !selected && "opacity-70",
      )}
    >
      <div className="flex items-start justify-between gap-2">
        {icon}
        {tag && (
          <span className="rounded-full border border-primary/40 bg-primary/10 px-1.5 py-px text-[9px] font-medium uppercase tracking-wider text-primary">
            {tag}
          </span>
        )}
      </div>
      <div data-tile-title className="mt-2 text-sm font-medium">
        {title}
      </div>
      <div className="mt-1 line-clamp-3 text-[11px] text-muted-foreground">{description}</div>
    </button>
  );
}

/** A square icon box for a tile without its own picture. */
export function TileIcon({
  selected = false,
  children,
}: {
  selected?: boolean;
  children: ReactNode;
}) {
  return (
    <span
      className={cn(
        "grid h-9 w-9 place-items-center rounded-lg",
        selected ? "bg-primary/15 text-primary" : "bg-background/60 text-muted-foreground",
      )}
    >
      {children}
    </span>
  );
}

export interface GalleryItem {
  key: string;
  /** What the search matches. */
  label: string;
  summary: string;
  tile: ReactNode;
}

/** A filter chip above the grid. */
export interface GalleryFilter {
  key: string;
  label: string;
}

/** Tiles side by side: `leading` tiles first on every page (e.g. "From
 *  scratch"), then `items`, searchable by name or description and paged so
 *  the grid stays two rows of four. With `filters`, chips above the grid
 *  pick one (`filter`); the caller narrows `items` to it. */
export function TileGallery({
  items,
  leading = [],
  heading,
  searchLabel,
  emptyText,
  filters,
  filter,
  onFilterChange,
}: {
  items: GalleryItem[];
  leading?: ReactNode[];
  heading?: string;
  searchLabel: string;
  emptyText: string;
  filters?: GalleryFilter[];
  filter?: string;
  onFilterChange?: (key: string) => void;
}) {
  const t = useT();
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    return q
      ? items.filter(
          (i) => i.label.toLowerCase().includes(q) || i.summary.toLowerCase().includes(q),
        )
      : items;
  }, [items, query]);
  useEffect(() => setPage(0), [query, filter]);
  const hasFilters = !!filters && filters.length > 0;
  const pageSize = Math.max(1, 8 - leading.length);
  const pages = Math.max(1, Math.ceil(matches.length / pageSize));
  const current = Math.min(page, pages - 1);
  const shown = matches.slice(current * pageSize, (current + 1) * pageSize);

  return (
    <div className="space-y-3">
      {(items.length > 0 || hasFilters) && (
        <div className="flex items-center justify-between gap-3">
          <div className="text-[10px] font-medium uppercase tracking-widest text-muted-foreground">
            {heading}
          </div>
          <label className="relative w-full max-w-xs">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={`${searchLabel} …`}
              aria-label={searchLabel}
              className="w-full rounded-md border border-border bg-background/40 py-1.5 pl-8 pr-3 text-sm outline-none focus:border-primary/50"
            />
          </label>
        </div>
      )}

      {hasFilters && (
        <div role="group" aria-label={t("Filter", "Filter")} className="flex flex-wrap gap-1.5">
          {filters.map((f) => (
            <button
              key={f.key}
              type="button"
              aria-pressed={f.key === filter}
              onClick={() => onFilterChange?.(f.key)}
              className={cn(
                "rounded-full border px-2.5 py-1 text-xs transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/50",
                f.key === filter
                  ? "border-primary bg-primary/10 text-primary"
                  : "border-border text-muted-foreground hover:border-primary/40 hover:text-foreground",
              )}
            >
              {f.label}
            </button>
          ))}
        </div>
      )}

      <div className="grid gap-2.5 sm:grid-cols-2 md:grid-cols-4">
        {leading}
        {shown.map((i) => (
          <Fragment key={i.key}>{i.tile}</Fragment>
        ))}
      </div>

      {(items.length > 0 || hasFilters) && shown.length === 0 && (
        <p className="rounded-xl border border-dashed border-border px-3 py-4 text-center text-xs text-muted-foreground">
          {emptyText}
        </p>
      )}

      {pages > 1 && (
        <nav
          aria-label={t("Pages", "Seiten")}
          className="flex items-center justify-between text-xs text-muted-foreground"
        >
          <span>
            {fill(t("Page {page} of {pages}", "Seite {page} von {pages}"), {
              page: String(current + 1),
              pages: String(pages),
            })}
          </span>
          <span className="flex items-center gap-1">
            <button
              type="button"
              onClick={() => setPage(current - 1)}
              disabled={current === 0}
              aria-label={t("Previous page", "Vorherige Seite")}
              className="grid h-7 w-7 place-items-center rounded-md border border-border transition hover:border-primary/40 disabled:cursor-not-allowed disabled:opacity-40"
            >
              <ChevronLeft className="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              onClick={() => setPage(current + 1)}
              disabled={current >= pages - 1}
              aria-label={t("Next page", "Nächste Seite")}
              className="grid h-7 w-7 place-items-center rounded-md border border-border transition hover:border-primary/40 disabled:cursor-not-allowed disabled:opacity-40"
            >
              <ChevronRight className="h-3.5 w-3.5" />
            </button>
          </span>
        </nav>
      )}
    </div>
  );
}

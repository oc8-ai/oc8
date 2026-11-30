import { ChevronLeft, ChevronRight, PenLine, Search } from "lucide-react";
import { type ReactNode, useEffect, useMemo, useState } from "react";
import { fill } from "@/components/connections/texts";
import { AgentAvatar } from "@/components/agent-avatar";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

/** One template the hire wizard can start from. */
export interface GalleryTemplate {
  capaId: string;
  label: string;
  summary: string;
  /** Hired into the person's own personal department. */
  personal: boolean;
}

/** "From scratch" is chosen: no template. */
const SCRATCH = "";

const GALLERY_PAGE_SIZE = 8;

function Tile({
  selected,
  onSelect,
  icon,
  title,
  description,
  tag,
}: {
  selected: boolean;
  onSelect: () => void;
  icon: ReactNode;
  title: string;
  description: string;
  tag?: string;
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
      <div className="mt-2 text-sm font-medium">{title}</div>
      <div className="mt-1 line-clamp-3 text-[11px] text-muted-foreground">{description}</div>
    </button>
  );
}

/** The wizard's first step: start from scratch or from one of the agent
 *  templates installed in the organisation, searchable and paged. */
export function AgentTemplateGallery({
  templates,
  selected,
  onSelect,
}: {
  templates: GalleryTemplate[];
  selected: string;
  onSelect: (capaId: string) => void;
}) {
  const t = useT();
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    const sorted = [...templates].sort(
      (a, b) => Number(b.personal) - Number(a.personal) || a.label.localeCompare(b.label),
    );
    return q
      ? sorted.filter(
          (tpl) => tpl.label.toLowerCase().includes(q) || tpl.summary.toLowerCase().includes(q),
        )
      : sorted;
  }, [templates, query]);
  useEffect(() => setPage(0), [query]);
  const pages = Math.max(1, Math.ceil(matches.length / GALLERY_PAGE_SIZE));
  const current = Math.min(page, pages - 1);
  const shown = matches.slice(current * GALLERY_PAGE_SIZE, (current + 1) * GALLERY_PAGE_SIZE);

  return (
    <div className="space-y-4">
      <Tile
        selected={selected === SCRATCH}
        onSelect={() => onSelect(SCRATCH)}
        icon={
          <span
            className={cn(
              "grid h-9 w-9 place-items-center rounded-lg",
              selected === SCRATCH
                ? "bg-primary/15 text-primary"
                : "bg-background/60 text-muted-foreground",
            )}
          >
            <PenLine className="h-5 w-5" />
          </span>
        }
        title={t("From scratch", "Von Grund auf")}
        description={t(
          "Describe the agent yourself: name, role, model, tools and triggers.",
          "Beschreibe den Agenten selbst: Name, Rolle, Modell, Tools und Auslöser.",
        )}
      />

      {templates.length > 0 && (
        <div className="space-y-3">
          <div className="flex items-center justify-between gap-3">
            <div className="text-[10px] font-medium uppercase tracking-widest text-muted-foreground">
              {fill(t("Or start from a template ({count})", "Oder aus einer Vorlage ({count})"), {
                count: String(templates.length),
              })}
            </div>
            <label className="relative w-full max-w-xs">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
              <input
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder={t("Search templates …", "Vorlagen durchsuchen …")}
                aria-label={t("Search templates", "Vorlagen durchsuchen")}
                className="w-full rounded-md border border-border bg-background/40 py-1.5 pl-8 pr-3 text-sm outline-none focus:border-primary/50"
              />
            </label>
          </div>

          {shown.length === 0 ? (
            <p className="rounded-xl border border-dashed border-border px-3 py-4 text-center text-xs text-muted-foreground">
              {t("No template matches your search.", "Keine Vorlage passt zu deiner Suche.")}
            </p>
          ) : (
            <div className="grid gap-2.5 sm:grid-cols-2 md:grid-cols-4">
              {shown.map((tpl) => (
                <Tile
                  key={tpl.capaId}
                  selected={selected === tpl.capaId}
                  onSelect={() => onSelect(tpl.capaId)}
                  icon={<AgentAvatar seed={tpl.label} size={36} background="squircle" ariaHidden />}
                  title={tpl.label}
                  description={tpl.summary}
                  tag={tpl.personal ? t("Personal", "Persönlich") : undefined}
                />
              ))}
            </div>
          )}

          {pages > 1 && (
            <nav
              aria-label={t("Template pages", "Vorlagenseiten")}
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
      )}
    </div>
  );
}

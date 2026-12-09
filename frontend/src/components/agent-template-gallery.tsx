import { PenLine } from "lucide-react";
import { useMemo } from "react";
import { fill } from "@/components/connections/texts";
import { AgentAvatar } from "@/components/agent-avatar";
import { ChoiceTile, TileGallery, TileIcon } from "@/components/tile-gallery";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

/** One template the hire wizard can start from. */
export interface GalleryTemplate {
  capaId: string;
  label: string;
  summary: string;
  /** Hired into the person's own personal department. */
  personal: boolean;
  /** An agent someone else shared as a template. */
  shared?: boolean;
  /** The avatar seed, when it is not the label (an agent's). */
  avatarSeed?: string;
}

/** Which templates the gallery shows: capa templates or existing agents. */
export type GalleryView = "capas" | "agents";

/** "From scratch" is chosen: no template. */
const SCRATCH = "";

/** The wizard's first step: start from scratch or from one of the agent
 *  templates installed in the organisation -- or, with `onViewChange`, from
 *  an existing agent --, side by side, searchable and paged ("From scratch"
 *  first on every page). */
export function AgentTemplateGallery({
  templates,
  selected,
  onSelect,
  view = "capas",
  onViewChange,
  loading = false,
}: {
  templates: GalleryTemplate[];
  selected: string;
  onSelect: (capaId: string) => void;
  view?: GalleryView;
  /** Shows the switch between capa templates and existing agents. */
  onViewChange?: (view: GalleryView) => void;
  /** The templates of this view are still loading: no empty state yet. */
  loading?: boolean;
}) {
  const t = useT();
  const items = useMemo(
    () =>
      [...templates]
        .sort((a, b) => Number(b.personal) - Number(a.personal) || a.label.localeCompare(b.label))
        .map((tpl) => ({
          key: tpl.capaId,
          label: tpl.label,
          summary: tpl.summary,
          tile: (
            <ChoiceTile
              selected={selected === tpl.capaId}
              onSelect={() => onSelect(tpl.capaId)}
              icon={
                <AgentAvatar
                  seed={tpl.avatarSeed || tpl.label}
                  size={36}
                  background="squircle"
                  ariaHidden
                />
              }
              title={tpl.label}
              description={tpl.summary}
              tag={
                tpl.shared
                  ? t("Shared", "Geteilt")
                  : tpl.personal
                    ? t("Personal", "Persönlich")
                    : undefined
              }
            />
          ),
        })),
    [templates, selected, onSelect, t],
  );
  const agents = view === "agents";

  return (
    <div className="space-y-3">
      {onViewChange && (
        <div
          role="radiogroup"
          aria-label={t("Start from", "Ausgangspunkt")}
          className="inline-flex rounded-lg border border-border bg-background/40 p-0.5 text-xs"
        >
          {(
            [
              ["capas", t("Capa templates", "Capa-Vorlagen")],
              ["agents", t("Existing agents", "Bestehende Agenten")],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              role="radio"
              aria-checked={view === key}
              onClick={() => view !== key && onViewChange(key)}
              className={cn(
                "rounded-md px-3 py-1.5 font-medium transition",
                view === key
                  ? "bg-primary/15 text-primary"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              {label}
            </button>
          ))}
        </div>
      )}
      <TileGallery
        // A fresh search and first page for each view.
        key={view}
        items={items}
        heading={fill(
          agents
            ? t(
                "From scratch or one of {count} agents",
                "Von Grund auf oder einer von {count} Agenten",
              )
            : t(
                "From scratch or one of {count} templates",
                "Von Grund auf oder eine von {count} Vorlagen",
              ),
          { count: String(templates.length) },
        )}
        searchLabel={
          agents
            ? t("Search agents", "Agenten durchsuchen")
            : t("Search templates", "Vorlagen durchsuchen")
        }
        emptyText={
          agents
            ? t("No agent matches your search.", "Kein Agent passt zu deiner Suche.")
            : t("No template matches your search.", "Keine Vorlage passt zu deiner Suche.")
        }
        leading={[
          <ChoiceTile
            key="scratch"
            selected={selected === SCRATCH}
            onSelect={() => onSelect(SCRATCH)}
            icon={
              <TileIcon selected={selected === SCRATCH}>
                <PenLine className="h-5 w-5" />
              </TileIcon>
            }
            title={t("From scratch", "Von Grund auf")}
            description={t(
              "Describe the agent yourself: name, role, model, tools and triggers.",
              "Beschreibe den Agenten selbst: Name, Rolle, Modell, Tools und Auslöser.",
            )}
          />,
        ]}
      />
      {agents && !loading && templates.length === 0 && (
        <p className="rounded-xl border border-dashed border-border px-3 py-4 text-center text-xs text-muted-foreground">
          {t(
            "No agents yet that you can use as a template.",
            "Noch keine Agenten, die du als Vorlage nutzen kannst.",
          )}
        </p>
      )}
    </div>
  );
}

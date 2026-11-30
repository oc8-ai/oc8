import { PenLine } from "lucide-react";
import { useMemo } from "react";
import { fill } from "@/components/connections/texts";
import { AgentAvatar } from "@/components/agent-avatar";
import { ChoiceTile, TileGallery, TileIcon } from "@/components/tile-gallery";
import { useT } from "@/lib/i18n";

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

/** The wizard's first step: start from scratch or from one of the agent
 *  templates installed in the organisation, side by side, searchable and
 *  paged ("From scratch" first on every page). */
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
              icon={<AgentAvatar seed={tpl.label} size={36} background="squircle" ariaHidden />}
              title={tpl.label}
              description={tpl.summary}
              tag={tpl.personal ? t("Personal", "Persönlich") : undefined}
            />
          ),
        })),
    [templates, selected, onSelect, t],
  );

  return (
    <TileGallery
      items={items}
      heading={fill(
        t(
          "From scratch or one of {count} templates",
          "Von Grund auf oder eine von {count} Vorlagen",
        ),
        { count: String(templates.length) },
      )}
      searchLabel={t("Search templates", "Vorlagen durchsuchen")}
      emptyText={t("No template matches your search.", "Keine Vorlage passt zu deiner Suche.")}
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
  );
}

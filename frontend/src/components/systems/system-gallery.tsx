// "Womit soll er arbeiten?" as a gallery: every system oc8 offers, in the
// same tiles, search and pages as the hire wizard's template picker, with
// chips for "connected" and each category.
import { Plug } from "lucide-react";
import { useMemo, useState } from "react";
import { fill } from "@/components/connections/texts";
import { categoryLabel, scopeLabel } from "@/components/systems/system-texts";
import { ChoiceTile, type GalleryItem, TileGallery, TileIcon } from "@/components/tile-gallery";
import { useT } from "@/lib/i18n";
import { type SystemEntry, useSystemIcon } from "@/lib/systems";

/** One tile: a catalogue system, or a custom MCP server (`entry` null). */
export interface GallerySystem {
  /** null: a custom server, not in the catalogue (R14). It toggles only. */
  entry: SystemEntry | null;
  key: string;
  label: string;
  summary: string;
  category: string | null;
  /** Picked for the agent. */
  inUse: boolean;
  /** Checked in the window, connected by the hire call. */
  pending: boolean;
  /** Why it can't be picked: drawn quieter, says so, ignores a click. */
  muted?: string;
  /** Overrides "connected" (a login this context uses; a custom server is
   *  always): e.g. a system a person signed in to elsewhere. */
  connected?: boolean;
}

/** The categories with a chip of their own; anything else is "More". */
const CATEGORIES = new Set(["erp", "crm", "communication", "office", "development", "content"]);
const MORE = "more";
const ALL = "all";
const CONNECTED = "connected";

function chipOf(system: GallerySystem): string {
  return system.category && CATEGORIES.has(system.category) ? system.category : MORE;
}

/** Connected for the context asked about: a login it uses, or a custom
 *  server (it is there already). */
function isConnected(system: GallerySystem): boolean {
  if (system.connected !== undefined) return system.connected;
  return system.entry ? system.entry.connectedScope !== null : true;
}

/** In use first, then those connecting on hire, then connected, then the
 *  rest; by name within each. */
function rank(system: GallerySystem): number {
  if (system.inUse) return 0;
  if (system.pending) return 1;
  return isConnected(system) ? 2 : 3;
}

function SystemTileIcon({ system, selected }: { system: GallerySystem; selected: boolean }) {
  const { data: url } = useSystemIcon(system.entry?.name ?? null);
  if (url) return <img src={url} alt="" className="h-9 w-9 rounded-lg object-contain" />;
  return (
    <TileIcon selected={selected}>
      <Plug className="h-4 w-4" />
    </TileIcon>
  );
}

export function SystemGallery({
  systems,
  onPick,
  heading,
}: {
  systems: GallerySystem[];
  onPick: (system: GallerySystem) => void;
  heading?: string;
}) {
  const t = useT();
  const [filter, setFilter] = useState(ALL);

  const sorted = useMemo(
    () => [...systems].sort((a, b) => rank(a) - rank(b) || a.label.localeCompare(b.label)),
    [systems],
  );

  const filters = useMemo(() => {
    const present = new Set(sorted.map(chipOf));
    const categories = [...present]
      .filter((c) => c !== MORE)
      .map((c) => ({ key: c, label: categoryLabel(c, t) }))
      .sort((a, b) => a.label.localeCompare(b.label));
    return [
      { key: ALL, label: t("All", "Alle") },
      { key: CONNECTED, label: t("Connected", "Verbunden") },
      ...categories,
      ...(present.has(MORE) ? [{ key: MORE, label: t("More", "Weitere") }] : []),
    ];
  }, [sorted, t]);

  // A chip whose systems are gone (e.g. the list changed) falls back to all.
  const active = filters.some((f) => f.key === filter) ? filter : ALL;
  const shown = sorted.filter((s) =>
    active === ALL
      ? true
      : active === CONNECTED
        ? isConnected(s) || s.inUse || s.pending
        : chipOf(s) === active,
  );

  function badge(system: GallerySystem): string {
    if (system.inUse) {
      const scope = system.entry?.connectedScope;
      return scope
        ? fill(t("In use · {scope}", "Wird genutzt · {scope}"), { scope: scopeLabel(scope, t) })
        : t("In use", "Wird genutzt");
    }
    if (system.pending) return t("Connecting on hire", "Wird verbunden");
    if (isConnected(system)) return t("Connected", "Verbunden");
    // Not "Connect": its German in the catalogue is "Verbinden".
    return t("Connect new", "Neu verbinden");
  }

  const items: GalleryItem[] = shown.map((system) => {
    const selected = system.inUse || system.pending;
    const blocked = !!system.muted && !selected;
    return {
      key: system.key,
      label: system.label,
      summary: system.summary,
      tile: (
        <ChoiceTile
          selected={selected}
          muted={blocked}
          onSelect={() => {
            if (!blocked) onPick(system);
          }}
          icon={<SystemTileIcon system={system} selected={selected} />}
          title={system.label}
          description={blocked ? system.muted! : system.summary}
          tag={badge(system)}
        />
      ),
    };
  });

  return (
    <TileGallery
      items={items}
      heading={heading ?? t("Systems", "Systeme")}
      searchLabel={t("Search systems", "Systeme suchen")}
      emptyText={t("No system matches.", "Kein System passt.")}
      filters={filters}
      filter={active}
      onFilterChange={setFilter}
    />
  );
}

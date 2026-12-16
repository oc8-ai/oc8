// What a stage may read, grouped by where it comes from: the start data, the
// current item (a for-each stage), the repeat (inside a round set) and each
// earlier stage's result fields (`AvailableData` lists them).

import {
  conditionPath,
  displayName,
  inRoundSet,
  itemPlaceholders,
  REPEAT_PLACEHOLDERS,
  resultPlaceholders,
  type StageDraft,
} from "@/components/flows/flow-draft";
import type { Tr } from "@/components/flows/inspector/fields";

/** One readable value: its `path` (as `{{path}}` or `$.path` read it) and
 *  the field it is, as shown. */
export interface DataField {
  path: string;
  field: string;
}

export interface DataGroup {
  key: string;
  /** "Start", "Item", "Repeat", or an earlier stage's name. */
  name: string;
  fields: DataField[];
}

/** What the stage at `index` may read: in its texts, or (`condition`) in a
 *  condition, which compares scalars only (a for-each stage's counts, no
 *  list, no path with whitespace: the server would refuse it). `startKeys`
 *  are the start data fields the flow reads so far, and those its triggers
 *  set; `eventPaths` the parts of a trigger's event they read (`event.from`),
 *  with the event itself offered whenever a trigger may start the flow. */
export function availableData(
  stages: StageDraft[],
  index: number,
  t: Tr,
  {
    condition = false,
    startKeys = [],
    eventPaths,
  }: { condition?: boolean; startKeys?: string[]; eventPaths?: string[] } = {},
): DataGroup[] {
  const groups: DataGroup[] = [
    {
      key: "start",
      name: t("Start", "Start"),
      fields: startKeys
        .filter((k) => !condition || conditionPath(k))
        .map((k) => ({ path: k, field: k })),
    },
  ];
  if (eventPaths) {
    const paths = [...new Set(eventPaths)].filter((p) => !condition || conditionPath(p));
    groups.push({
      key: "event",
      name: t("Event", "Ereignis"),
      fields: (condition ? paths : ["event", ...paths.filter((p) => p !== "event")]).map((p) => ({
        path: p,
        field: p === "event" ? t("the event", "das Ereignis") : p.slice("event.".length),
      })),
    });
  }
  if (!condition && stages[index]?.kind === "for_each") {
    groups.push({
      key: "item",
      name: t("Item", "Eintrag"),
      fields: itemPlaceholders(stages, index).map((p) => ({
        path: p,
        field: p === "item" ? t("the item", "der Eintrag") : p.slice("item.".length),
      })),
    });
  }
  if (!condition && inRoundSet(stages, index)) {
    groups.push({
      key: "repeat",
      name: t("Repeat", "Wiederholung"),
      fields: REPEAT_PLACEHOLDERS.map((p) => ({ path: p, field: p.slice("repeat.".length) })),
    });
  }
  const byStage = new Map<string, DataField[]>();
  for (const path of resultPlaceholders(stages, index, { condition })) {
    const [, id, , field] = path.split(".");
    byStage.set(id, [...(byStage.get(id) ?? []), { path, field }]);
  }
  for (const [id, fields] of byStage) {
    const stage = stages.find((s) => s.id === id);
    groups.push({ key: `stage:${id}`, name: stage ? displayName(stage) : id, fields });
  }
  return groups.filter((g) => g.fields.length > 0 || g.key === "start");
}

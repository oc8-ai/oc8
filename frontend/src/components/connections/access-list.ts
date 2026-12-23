// The value of an `access_list` field: which entries a login may use, each
// with one level. A JSON object as text (`{"<entry>":"<level>"}`), "" for
// none; the server's rules are in backend/src/oc8/credentials/access_list.py.

/** Most entries one list may name. */
export const MAX_ENTRIES = 200;
/** Longest name of an entry. */
export const MAX_ENTRY_LENGTH = 128;
const ENTRY_NAME = /^[a-z0-9_]+(\.[a-z0-9_]+)*$/;

/** The stored list as entry -> level, unknown ones included; null when the
 *  text is no such list. A Map, so an entry may carry any name. */
export function parseAccessList(value: string): Map<string, string> | null {
  if (!value.trim()) return new Map();
  let parsed: unknown;
  try {
    parsed = JSON.parse(value);
  } catch {
    return null;
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) return null;
  const entries = Object.entries(parsed);
  if (entries.some(([, level]) => typeof level !== "string")) return null;
  return new Map(entries as [string, string][]);
}

/** The list as the server stores it: sorted, no blanks, "" for no entry. */
export function formatAccessList(list: ReadonlyMap<string, string>): string {
  if (list.size === 0) return "";
  const pairs = [...list.keys()]
    .sort()
    .map((entry) => `${JSON.stringify(entry)}:${JSON.stringify(list.get(entry))}`);
  return `{${pairs.join(",")}}`;
}

/** Why a typed (trimmed) name cannot be an entry, or null when it can. */
export function entryNameProblem(name: string): "empty" | "too_long" | "pattern" | null {
  if (!name) return "empty";
  if (name.length > MAX_ENTRY_LENGTH) return "too_long";
  return ENTRY_NAME.test(name) ? null : "pattern";
}

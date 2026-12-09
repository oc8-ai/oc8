// A shared department's frame entry as the connections lists write it. Its
// limits from before the rules are dormant for agents with rules, but an
// agent still running without rules of its own reads them, and new hires
// start from them -- so switching a connection or its default login sends
// the stored entry back unchanged (the backend accepts unchanged limits on
// a shared department), and only "Alte Grenzen entfernen" drops them.

type Entry = Record<string, unknown>;

/** The keys `PUT /departments/{id}/tools` takes (`ToolPolicyWriteDTO`, which
 *  refuses any other): an old template's `write`/`send` is never sent back. */
const WRITE_KEYS = [
  "enabled",
  "read",
  "modify",
  "approval_eur",
  "approval_actions",
  "only",
  "conditions",
  "limits",
  "default_connection_id",
] as const;

/** `raw` with only the keys the write side takes. */
export function writable(raw: Entry): Entry {
  const out: Entry = {};
  for (const key of WRITE_KEYS) if (key in raw) out[key] = raw[key];
  return out;
}

/** Every entry of `tools`, writable. */
export function writableTools(tools: Record<string, Entry>): Record<string, Entry> {
  return Object.fromEntries(Object.entries(tools).map(([k, v]) => [k, writable(v ?? {})]));
}

/** `raw` with only `enabled` (and, when given, the default login) changed;
 *  a connection the frame does not name yet is added open. */
export function keptEntry(raw: Entry | undefined, enabled: boolean, login?: string | null): Entry {
  const entry: Entry = raw ? { ...writable(raw), enabled } : { enabled, read: true, modify: true };
  if (login !== undefined) entry.default_connection_id = login;
  return entry;
}

/** `raw` without its limits: on or off, all rights, its default login. */
export function withoutLimits(raw: Entry | undefined, enabled: boolean): Entry {
  const login = raw?.default_connection_id;
  return {
    enabled,
    read: true,
    modify: true,
    default_connection_id: typeof login === "string" && login ? login : null,
  };
}

const nonEmpty = (v: unknown) => Array.isArray(v) && v.length > 0;

/** Whether `raw` holds a limit beyond on/off, as the runtime reads it: a
 *  right not set to true is withheld (`ToolPolicy.from_json`). */
export function hasLimits(raw: Entry | undefined): boolean {
  if (!raw) return false;
  return (
    raw.read !== true ||
    raw.modify !== true ||
    (raw.approval_eur !== undefined && raw.approval_eur !== null) ||
    nonEmpty(raw.approval_actions) ||
    nonEmpty(raw.only) ||
    nonEmpty(raw.conditions) ||
    nonEmpty(raw.limits)
  );
}

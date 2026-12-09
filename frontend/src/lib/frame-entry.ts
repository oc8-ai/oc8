// A shared department's frame entry as the connections lists write it. Its
// limits from before the rules are dormant for agents with rules, but an
// agent still running without rules of its own reads them, and new hires
// start from them -- so switching a connection or its default login sends
// the stored entry back unchanged (the backend accepts unchanged limits on
// a shared department), and only "Alte Grenzen entfernen" drops them.

type Entry = Record<string, unknown>;

/** `raw` with only `enabled` (and, when given, the default login) changed;
 *  a connection the frame does not name yet is added open. */
export function keptEntry(raw: Entry | undefined, enabled: boolean, login?: string | null): Entry {
  const entry: Entry = raw ? { ...raw, enabled } : { enabled, read: true, modify: true };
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

/** Whether `raw` holds a limit beyond on/off (`guardrails.assignment.guardrail_fields`). */
export function hasLimits(raw: Entry | undefined): boolean {
  if (!raw) return false;
  return (
    ("read" in raw && raw.read !== true) ||
    ("modify" in raw && raw.modify !== true) ||
    (raw.approval_eur !== undefined && raw.approval_eur !== null) ||
    nonEmpty(raw.approval_actions) ||
    nonEmpty(raw.only) ||
    nonEmpty(raw.conditions) ||
    nonEmpty(raw.limits)
  );
}

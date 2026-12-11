// Where the flow editor keeps unpublished drafts in localStorage, and how a
// sign-out forgets them all: on a shared browser the next person must not
// be offered the last one's edits.

export const FLOW_DRAFT_PREFIX = "oc8-flow-draft-";

/** Remove every kept flow draft, of every tenant and person. */
export function forgetFlowDrafts(): void {
  try {
    const keys: string[] = [];
    for (let i = 0; i < window.localStorage.length; i++) {
      const key = window.localStorage.key(i);
      if (key?.startsWith(FLOW_DRAFT_PREFIX)) keys.push(key);
    }
    for (const key of keys) window.localStorage.removeItem(key);
  } catch {
    /* blocked storage kept nothing */
  }
}

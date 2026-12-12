// Where the flow editor keeps unpublished drafts in localStorage, and how a
// sign-out forgets them all: on a shared browser the next person must not
// be offered the last one's edits.

export const FLOW_DRAFT_PREFIX = "oc8-flow-draft-";

/** Set by a sign-out until the next sign-in: an editor still open (its
 *  autosave, its unload or unmount handler) must not write its draft back
 *  after the drafts were forgotten. */
let signedOut = false;

export function flowDraftsHeld(): boolean {
  return signedOut;
}

/** Remove every kept flow draft, of every tenant and person, and keep any
 *  more from being written until someone signs in again. */
export function forgetFlowDrafts(): void {
  signedOut = true;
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

/** Someone signed in: drafts may be kept again. */
export function allowFlowDrafts(): void {
  signedOut = false;
}

// Where the flow editor keeps unpublished drafts in localStorage, and how a
// sign-out forgets them all: on a shared browser the next person must not
// be offered the last one's edits.

export const FLOW_DRAFT_PREFIX = "oc8-flow-draft-";

const FNV_OFFSET = 0xcbf29ce484222325n;
const FNV_PRIME = 0x100000001b3n;
const U64 = 0xffffffffffffffffn;

/** A short hash of `text` (64-bit FNV-1a, hex): synchronous, so a key can be
 *  built while rendering. Not for secrets; it only keeps a person's subject
 *  (an OIDC `sub` may be an email) out of the key names. */
export function shortHash(text: string): string {
  let h = FNV_OFFSET;
  for (const byte of new TextEncoder().encode(text)) {
    h = ((h ^ BigInt(byte)) * FNV_PRIME) & U64;
  }
  return h.toString(16).padStart(16, "0");
}

/** What the keys of one person's drafts begin with. */
export const flowDraftPrefix = (tenantId: string, userId: string) =>
  `${FLOW_DRAFT_PREFIX}${tenantId}-${shortHash(userId)}-`;

/** Set by a sign-out until the next sign-in: an editor still open (its
 *  autosave, its unload or unmount handler) must not write its draft back
 *  after the drafts were forgotten. */
let signedOut = false;

export function flowDraftsHeld(): boolean {
  return signedOut;
}

/** Remove every kept flow draft, of every tenant and person, and keep any
 *  more from being written until someone signs in again. `except`: whoever is
 *  signed in by now in another tab may have drafts there already. */
export function forgetFlowDrafts(except?: { tenantId: string; userId: string }): void {
  signedOut = true;
  const theirs = except && flowDraftPrefix(except.tenantId, except.userId);
  try {
    const keys: string[] = [];
    for (let i = 0; i < window.localStorage.length; i++) {
      const key = window.localStorage.key(i);
      if (!key?.startsWith(FLOW_DRAFT_PREFIX) || (theirs && key.startsWith(theirs))) continue;
      keys.push(key);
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

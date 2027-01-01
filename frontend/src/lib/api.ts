// Thin client for the oc8 control-plane API.
//
// Dev auth: there is no silent auto-login. `getToken()` returns whatever is
// stored and nothing else -- if nothing is stored, the caller finds out by
// the throw, not by quietly becoming org_admin. `<DevSignIn>` is the only
// thing that ever calls `/auth/dev-login` and stores what it gets back.

import { stopSpeech } from "@/components/conversation/voice/speech-player";

import { purgeAppCaches } from "./app-worker";
import { allowFlowDrafts, forgetFlowDrafts } from "./flow-draft-storage";
import { resetPython } from "./python-reset";
import { dropSearchedWord, forgetReturnPath } from "./return-path";

const API_URL =
  (import.meta.env.VITE_API_URL as string | undefined) ?? "http://localhost:8099/api/v1";
const TOKEN_KEY = "oc8-dev-token";
export const COMMUNITY_TOKEN_KEY = "oc8-community-token";
/** Set by every local sign-out, cleared by the next explicit sign-in. While it
 *  is set the remember cookie is never used to sign back in: a sign-out the
 *  server could not be told about (offline, a timeout) must not be undone at
 *  the next start. Not the same as the token, which a refresh also writes. */
export const SIGNED_OUT_KEY = "oc8-signed-out";

function isMarkedSignedOut(): boolean {
  return typeof window !== "undefined" && window.localStorage.getItem(SIGNED_OUT_KEY) === "1";
}

/** Set once another tab has ended the session this page shows, until its reload.
 *  The stored token is somebody else's then: this page sends nothing under it
 *  and neither writes nor clears it. */
let over = false;

function assertNotOver(): void {
  if (over) throw new Error("the sign-in changed in another tab");
}

/** Where the access token is read, written and cleared. */
export interface TokenStore {
  get(): string | null;
  set(token: string): void;
  clear(): void;
}

/** The default: the access token lives in localStorage under `COMMUNITY_TOKEN_KEY`. */
const localStorageTokenStore: TokenStore = {
  get: () =>
    typeof window !== "undefined" ? window.localStorage.getItem(COMMUNITY_TOKEN_KEY) : null,
  set: (token) => {
    if (typeof window !== "undefined") window.localStorage.setItem(COMMUNITY_TOKEN_KEY, token);
  },
  clear: () => {
    if (typeof window !== "undefined") window.localStorage.removeItem(COMMUNITY_TOKEN_KEY);
  },
};

let tokenStore: TokenStore = localStorageTokenStore;

/** An edition may keep the access token elsewhere, for example in memory.
 *  `null` restores the default localStorage store. Every read, write and
 *  clear of the access token in core goes through the store set here. */
export function setTokenStore(store: TokenStore | null): void {
  tokenStore = store ?? localStorageTokenStore;
}

/** Keeps a freshly issued access token in the current token store. */
export function setCommunityToken(token: string): void {
  if (over) return;
  // Only a sign-in stores a token this way (the password login, a second
  // factor, setup) -- a refresh writes through `tokenStore` directly.
  if (typeof window !== "undefined") window.localStorage.removeItem(SIGNED_OUT_KEY);
  allowFlowDrafts();
  tokenStore.set(token);
}

async function getToken(): Promise<string> {
  assertNotOver();
  // Check for community token first (single-instance auth)
  const communityToken = tokenStore.get();
  if (communityToken) return communityToken;
  // Fall back to dev token
  const stored = typeof window !== "undefined" ? window.localStorage.getItem(TOKEN_KEY) : null;
  if (stored) return stored;
  throw new Error("not signed in");
}

export function hasCommunitySession(): boolean {
  return tokenStore.get() !== null;
}

/** Lets go of what this page and device hold of whoever was signed in, the
 *  token aside: a chat's Python sandbox (with any file it was given), an answer
 *  being read aloud (or kept for the next tap), the app's cached files, the
 *  flow editor's unpublished drafts, the page to return to and a searched word
 *  in the address. Every end of a session comes through here.
 *  `next`: whose drafts stay, where another tab has somebody signed in. */
function forgetPerson(next: string | null = null): void {
  const claims = next === null ? null : tokenClaims(next);
  const steps = [
    resetPython,
    stopSpeech,
    purgeAppCaches,
    () =>
      forgetFlowDrafts(
        typeof claims?.sub === "string" && typeof claims.tenant_id === "string"
          ? { tenantId: claims.tenant_id, userId: claims.sub }
          : undefined,
      ),
    forgetReturnPath,
    dropSearchedWord,
  ];
  for (const step of steps) {
    try {
      step();
    } catch (error) {
      // One that fails must keep neither the others nor the reload from happening.
      console.error(error);
    }
  }
}

/** The local half of a community sign-out, without the reload: marks this
 *  device signed out (so the remember cookie is not used to sign back in, even
 *  if the tab closes right now or the server was never told) and drops the
 *  token and everything the session held. Idempotent. A FORCED sign-out (a 401
 *  nothing could renew) runs it too, also when the refresh failed only because
 *  the server was unreachable: failing closed, the person signs in again. */
export function endLocalSession(): void {
  if (typeof window === "undefined" || over) return;
  window.localStorage.setItem(SIGNED_OUT_KEY, "1");
  tokenStore.clear();
  forgetPerson();
}

/** Clears the local session and, if the identity provider has an external SSO
 *  session (e.g. Keycloak in oc8-saas), redirects to its logout endpoint --
 *  otherwise reloads in place, same as before this existed. Owns its own
 *  end-of-flow navigation: a caller-side reload right after would race the
 *  SSO redirect and win, silently cancelling it.
 *  `ended`: the caller has cleared the local session already. */
export async function logoutCommunity({ ended = false } = {}): Promise<void> {
  if (typeof window === "undefined" || over) return;
  if (!ended) endLocalSession();
  else if (hasCommunitySession() && !isMarkedSignedOut()) {
    // Somebody has signed in since, in another tab: theirs to keep. A token
    // beside the mark is none of a sign-in, but of a renewal that ended late.
    window.location.reload();
    return;
  }
  // /auth/config is unguarded, so this works with the token already gone.
  try {
    const res = await fetch(`${API_URL}/auth/config`);
    // The provider's session may be the other person's by now.
    if (over) return;
    if (res.ok && (isMarkedSignedOut() || !hasCommunitySession())) {
      const config = (await res.json()) as { ssoLogoutUrl?: string | null };
      if (config.ssoLogoutUrl) {
        // Without post_logout_redirect_uri, Keycloak shows its own logout
        // confirmation page instead of returning here automatically.
        const separator = config.ssoLogoutUrl.includes("?") ? "&" : "?";
        window.location.href = `${config.ssoLogoutUrl}${separator}post_logout_redirect_uri=${encodeURIComponent(window.location.origin)}`;
        return;
      }
    }
  } catch {
    // Network hiccup on the way out -- the local session is already cleared.
  }
  window.location.reload();
}

export interface DevTenant {
  id: string;
  name: string;
  slug: string;
  region: string;
}

export interface DevMemberSeat {
  departmentId: string;
  departmentName: string;
  seatRole: string;
}

export interface DevMember {
  id: string;
  subject: string;
  displayName: string;
  allDepartments: boolean;
  seats: DevMemberSeat[];
  roleId: string | null;
  roleName: string;
}

/** The sole "am I signed in" signal in dev mode. No separate signed-out flag:
 * signing out removes the token, and its absence is what shows `<DevSignIn>`
 * (see routes/__root.tsx). Two flags that could disagree with each other was
 * a state this code no longer has to reason about. */
export function hasDevSession(): boolean {
  return typeof window !== "undefined" && window.localStorage.getItem(TOKEN_KEY) !== null;
}

export function logoutDev(): void {
  if (typeof window === "undefined" || over) return;
  window.localStorage.removeItem(TOKEN_KEY);
  forgetPerson();
}

export async function loginDev(opts: {
  tenantId?: string;
  subject?: string;
  role?: string;
}): Promise<void> {
  assertNotOver();
  const body: Record<string, string> = {};
  if (opts.tenantId) body.tenantId = opts.tenantId;
  if (opts.subject) body.subject = opts.subject;
  if (opts.role) body.role = opts.role;
  const res = await fetch(`${API_URL}/auth/dev-login`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`dev-login failed: ${res.status}`);
  const data = (await res.json()) as { token: string };
  assertNotOver();
  window.localStorage.setItem(TOKEN_KEY, data.token);
  allowFlowDrafts();
}

export async function listDevTenants(): Promise<DevTenant[]> {
  const res = await fetch(`${API_URL}/auth/dev-tenants`);
  if (!res.ok) throw new Error(`tenant list failed: ${res.status}`);
  return (await res.json()) as DevTenant[];
}

export async function listDevMembers(tenantId: string): Promise<DevMember[]> {
  // A plain query param, not a JSON body -- FastAPI does not camelCase these,
  // so it is `tenant_id` on the wire. See auth.py's `dev_members` docstring:
  // sending `tenantId` here silently returns ACME's list instead of a 422.
  const res = await fetch(`${API_URL}/auth/dev-members?tenant_id=${encodeURIComponent(tenantId)}`);
  if (!res.ok) throw new Error(`member list failed: ${res.status}`);
  return (await res.json()) as DevMember[];
}

export async function createDevTenant(
  body: Pick<DevTenant, "name" | "slug" | "region">,
): Promise<DevTenant> {
  const res = await fetch(`${API_URL}/auth/dev-tenants`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw await toError(res);
  return (await res.json()) as DevTenant;
}

/** Asked on a 401 before the session is dropped. Resolves `true` once a fresh
 *  token is in place for `getToken()` to read, `false` (or rejects) when the
 *  session cannot be renewed. Unset by default: an edition that renews the
 *  session itself registers one, and it takes precedence. Without one, the
 *  core default swaps the remember cookie for a token (see `refreshFromCookie`);
 *  when that is unavailable too, a 401 signs out at once. */
export type SessionRenewer = () => Promise<boolean>;

let sessionRenewer: SessionRenewer | null = null;
// The renewal in flight, if any. Every request that hits a 401 while it runs
// waits on this same promise, so a burst of expired requests (a laptop waking
// up, say) costs one renewal, not one per request.
let renewal: Promise<boolean> | null = null;

export function setSessionRenewer(fn: SessionRenewer | null): void {
  sessionRenewer = fn;
  renewal = null;
  signingOut = null;
  aheadRenewal = null;
  aheadRenewalUnsupported = false;
  cookieRefreshUnsupported = false;
}

// The core default renewer, used only while no edition registered its own: the
// httpOnly remember cookie (path `/api/v1/auth`, never readable here)
// is swapped for a fresh access token. A 404 means the feature is off or
// another identity provider keeps the sessions; it is not asked again.
let cookieRefreshUnsupported = false;

type RestoreOutcome = "restored" | "refused" | "unreachable";
// How the last cookie refresh ended: `unreachable` (a network error or a 5xx)
// is a failure to ASK, not an answer, so the boot does not take it for a
// sign-out.
let lastCookieOutcome: RestoreOutcome = "refused";

// Stopped when the session is over: the answer would set the cookie of the
// person before again.
let cookieRefresh: AbortController | null = null;

const refreshFromCookie: SessionRenewer = async () => {
  lastCookieOutcome = "refused";
  const before = tokenStore.get();
  cookieRefresh = new AbortController();
  try {
    const res = await fetch(`${API_URL}/auth/session/refresh`, {
      method: "POST",
      headers: { "x-oc8-auth": "1" },
      credentials: "include",
      signal: cookieRefresh.signal,
    });
    if (res.status === 404) {
      cookieRefreshUnsupported = true;
      return false;
    }
    if (res.status >= 500) {
      lastCookieOutcome = "unreachable";
      return false;
    }
    if (!res.ok) return false;
    const body = (await res.json()) as { token?: unknown };
    if (typeof body.token !== "string") return false;
    if (over || isMarkedSignedOut()) return false;
    // Another tab was faster. Its token stays: whose it is, `request` looks.
    const now = tokenStore.get();
    if (now !== before) {
      lastCookieOutcome = now === null ? "refused" : "restored";
      return now !== null;
    }
    tokenStore.set(body.token);
    lastCookieOutcome = "restored";
    return true;
  } catch {
    lastCookieOutcome = "unreachable";
    return false;
  }
};

// Renewing AHEAD of expiry. A token lives an hour and a 401 has nothing left to
// renew it with, so whoever was still at work an hour after signing in -- in the
// middle of configuring an agent, say -- was signed out on the next request and
// lost everything unsaved. So once a request succeeds with a token past half
// its life, it is swapped in the background for a fresh one
// (`POST /auth/session/renew`, capped server-side at a day after the sign-in).
// One attempt at a time; a server that does not renew sessions this way (an
// edition whose identity provider renews them itself) answers 404 and is not
// asked again.
let aheadRenewal: Promise<void> | null = null;
let aheadRenewalUnsupported = false;

function tokenClaims(token: string): Record<string, unknown> | null {
  try {
    const part = token.split(".")[1];
    if (!part) return null;
    return JSON.parse(atob(part.replace(/-/g, "+").replace(/_/g, "/"))) as Record<string, unknown>;
  } catch {
    return null;
  }
}

function tokenTimes(token: string): { iat: number; exp: number } | null {
  const claims = tokenClaims(token);
  return typeof claims?.iat === "number" && typeof claims.exp === "number"
    ? { iat: claims.iat, exp: claims.exp }
    : null;
}

/** Whom a token stands for. One that cannot be read stands for itself: whether
 *  the next one is the same person's cannot be told then. */
function personOf(token: string | null): string | null {
  const claims = token === null ? null : tokenClaims(token);
  return typeof claims?.sub === "string"
    ? JSON.stringify([claims.tenant_id ?? null, claims.sub])
    : token;
}

/** Two tokens that both say whom they stand for, and it is not the same one. */
function areTwoPersons(a: string, b: string): boolean {
  return tokenClaims(a) !== null && tokenClaims(b) !== null && personOf(a) !== personOf(b);
}

/** Whether what another tab stored ends the session this tab shows. A renewed
 *  token of the same person does not. */
function endsThisSession(event: StorageEvent): boolean {
  if (event.storageArea !== window.localStorage) return false;
  if (event.key === null) return true;
  const elsewhere = tokenStore !== localStorageTokenStore;
  // An edition may keep the token where no tab hears of it, not so this mark.
  // Otherwise the token itself goes right after it.
  if (event.key === SIGNED_OUT_KEY) return elsewhere && event.newValue === "1";
  if (event.key !== TOKEN_KEY && (elsewhere || event.key !== COMMUNITY_TOKEN_KEY)) return false;
  // In the order of `getToken`. The event's own values: by now more may have changed.
  const person = (value: string | null) => {
    const community = event.key === COMMUNITY_TOKEN_KEY ? value : tokenStore.get();
    const dev = event.key === TOKEN_KEY ? value : window.localStorage.getItem(TOKEN_KEY);
    return personOf(community ?? dev);
  };
  const before = person(event.oldValue);
  return before !== null && person(event.newValue) !== before;
}

/** The token this page would use, whoever's it is by now. */
const storedToken = () => tokenStore.get() ?? window.localStorage.getItem(TOKEN_KEY);

/** Remembers who is signed in, and tells later whether somebody else is. */
export function rememberPerson(): () => boolean {
  const before = storedToken();
  return () => {
    const now = storedToken();
    return now !== null && (before === null || areTwoPersons(before, now));
  };
}

/** Calls back when another tab signs in as somebody else or signs out, once
 *  what this tab holds of the person before is let go. From then on this page
 *  sends nothing more (`over`); the caller takes everything off the screen and
 *  reloads. The new session is the other tab's: neither its token nor the
 *  sign-out mark is touched. Returns how to stop. */
export function whenAnotherPersonSignsIn(callback: () => void): () => void {
  const end = () => {
    over = true;
    cookieRefresh?.abort();
    forgetPerson(storedToken());
    callback();
  };
  const onStorage = (event: StorageEvent) => {
    if (endsThisSession(event)) end();
  };
  // A page the browser keeps for a step back hears of no storage meanwhile.
  let left: string | null = null;
  const onHide = () => {
    left = personOf(storedToken());
  };
  const onShow = (event: PageTransitionEvent) => {
    if (event.persisted && left !== null && personOf(storedToken()) !== left) end();
  };
  window.addEventListener("storage", onStorage);
  window.addEventListener("pagehide", onHide);
  window.addEventListener("pageshow", onShow);
  return () => {
    window.removeEventListener("storage", onStorage);
    window.removeEventListener("pagehide", onHide);
    window.removeEventListener("pageshow", onShow);
  };
}

function renewAheadIfAging(token: string): void {
  if (aheadRenewalUnsupported || aheadRenewal || tokenStore.get() !== token) return;
  const times = tokenTimes(token);
  if (!times || Date.now() / 1000 < (times.iat + times.exp) / 2) return;
  aheadRenewal = (async () => {
    try {
      const res = await fetch(`${API_URL}/auth/session/renew`, {
        method: "POST",
        headers: { authorization: `Bearer ${token}` },
      });
      if (res.status === 404) {
        aheadRenewalUnsupported = true;
        return;
      }
      if (!res.ok) return;
      const body = (await res.json()) as { token?: unknown };
      // Only if nothing else replaced or cleared the token meanwhile.
      if (typeof body.token === "string" && !over && tokenStore.get() === token) {
        tokenStore.set(body.token);
      }
    } catch {
      // Tried again on the next request; the current token is still good.
    } finally {
      aheadRenewal = null;
    }
  })();
}

function renewSession(): Promise<boolean> {
  if (over) return Promise.resolve(false);
  const renewer =
    sessionRenewer ?? (cookieRefreshUnsupported || isMarkedSignedOut() ? null : refreshFromCookie);
  if (!renewer) return Promise.resolve(false);
  if (!renewal) {
    const attempt: Promise<boolean> = (async () => {
      try {
        return (await renewer()) === true;
      } catch {
        return false;
      }
    })().finally(() => {
      if (renewal === attempt) renewal = null;
    });
    renewal = attempt;
  }
  return renewal;
}

// The sign-out in flight, if any. When a renewal fails, every request that
// waited on it resumes at once; without this, the first one clears the token
// and awaits `/auth/config`, and the rest see no community session, take the
// dev branch and reload -- cancelling the SSO logout redirect.
let signingOut: Promise<never> | null = null;

/** Whether the app starts without a usable access token: none stored (and no
 *  dev session), or one whose `exp` has passed. A token it cannot read is left
 *  to the server. False on the server, which has no storage, and after a
 *  sign-out on this device (`SIGNED_OUT_KEY`). */
export function needsSessionRestore(): boolean {
  if (typeof window === "undefined" || isMarkedSignedOut()) return false;
  const token = tokenStore.get();
  if (!token) return !hasDevSession();
  return tokenExpired(token);
}

function tokenExpired(token: string): boolean {
  const times = tokenTimes(token);
  return times !== null && times.exp <= Date.now() / 1000;
}

/** Tries once to get an access token back through the remember cookie before
 *  the sign-in is shown. `restored`: the token is stored. `refused`: a 401,
 *  403 or 404, or nothing to ask (an edition renews sessions itself, or this
 *  device signed out) -- an expired stored token is dropped, and the sign-in is
 *  right. `unreachable`: a network error or a 5xx; the answer is unknown.
 *  Shares one attempt with any 401 renewing at once. */
export async function restoreSession(): Promise<RestoreOutcome> {
  if (sessionRenewer || over) return "refused";
  let outcome: RestoreOutcome = "refused";
  const before = tokenStore.get();
  if (!cookieRefreshUnsupported && !isMarkedSignedOut()) {
    outcome = (await renewSession()) ? "restored" : lastCookieOutcome;
  }
  if (outcome === "refused" && !over) {
    const token = tokenStore.get();
    if (token && token === before && tokenExpired(token)) tokenStore.clear();
  }
  return outcome;
}

/** Ends this device's remembered session on the server and clears its cookie.
 *  Waits at most 3 seconds and never throws. Resolves `true` when the server
 *  confirmed it, or when there is nothing to tell (an edition or identity
 *  provider that keeps sessions itself), `false` when it could not be reached
 *  or refused: the caller still signs out locally, and says so. */
export async function signOutOnServer(): Promise<boolean> {
  if (over || sessionRenewer || cookieRefreshUnsupported) return true;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 3000);
  try {
    const res = await fetch(`${API_URL}/auth/session/sign-out`, {
      method: "POST",
      headers: { "x-oc8-auth": "1" },
      credentials: "include",
      signal: controller.signal,
    });
    if (res.status === 404) {
      cookieRefreshUnsupported = true;
      return true;
    }
    return res.ok;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

/** "Sign out on all devices": revokes every remembered session of the caller.
 *  Throws an `ApiError` (a 404 where another identity provider keeps the
 *  sessions); the caller signs out locally afterwards. */
export async function revokeAllSessions(): Promise<void> {
  await request<void>("POST", "/auth/sessions/revoke-all", undefined, {
    headers: { "x-oc8-auth": "1" },
    credentials: "include",
  });
}

/** `refused`: the token nothing could renew. Only that one is dropped: another
 *  tab may have stored a good one since, of the same person or the next. */
function signOutExpired(refused: string): Promise<never> {
  assertNotOver();
  const now = storedToken();
  if (now !== null && now !== refused) {
    return Promise.reject(new Error("the sign-in changed in another tab"));
  }
  signingOut ??= (async (): Promise<never> => {
    // The token died (its TTL, or a role that stopped resolving) and nothing
    // could renew it. Drop it and reload: <DevSignIn>/<CommunitySignIn>
    // reappears because `hasDevSession()`/`hasCommunitySession()` is now
    // false, which is a real screen a person can act on instead of every open
    // query failing red one at a time. Community mode is checked first,
    // mirroring `getToken()`'s own precedence above -- clearing the wrong key
    // here left the expired community token in place, so the reload just
    // re-sent it and got another 401, forever.
    if (hasCommunitySession()) {
      // Owns its own reload/SSO-redirect -- see its doc comment.
      await logoutCommunity();
    } else {
      logoutDev();
      if (typeof window !== "undefined") window.location.reload();
    }
    throw new Error("session expired — signing in again");
  })();
  return signingOut;
}

async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  extra?: {
    headers?: Record<string, string>;
    credentials?: RequestCredentials;
    cache?: RequestCache;
  },
): Promise<T> {
  const send = (token: string) =>
    fetch(`${API_URL}${path}`, {
      method,
      credentials: extra?.credentials,
      cache: extra?.cache,
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${token}`,
        ...extra?.headers,
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  const token = await getToken();
  let res = await send(token);
  if (res.status === 401) {
    assertNotOver();
    // One retry at most, and only with a token that differs from the one just
    // refused: either another request already renewed the session while this
    // one was in flight, or the renewer just did. A second 401 signs out --
    // it never asks again, so a renewer that "succeeds" with a token the API
    // still refuses cannot loop. A truly revoked token therefore costs one
    // renewal before the sign-out.
    let current = await getToken().catch(() => null);
    if (current === token) {
      const renewed = await renewSession();
      // Read again also after a failure: another tab may have done it meanwhile.
      current = await getToken().catch(() => null);
      // The renewal could not ASK (a network error or a 5xx on the refresh): that
      // is no answer, so the person is not signed out for it. The request fails
      // like any other and works again when the server does.
      if (
        !renewed &&
        current === token &&
        !sessionRenewer &&
        lastCookieOutcome === "unreachable" &&
        !cookieRefreshUnsupported &&
        !isMarkedSignedOut()
      ) {
        throw await toError(res);
      }
    }
    assertNotOver();
    // Stored already, though this tab has not been told yet: neither send this
    // in the other person's name nor sign them out.
    if (current !== null && areTwoPersons(token, current)) {
      throw new Error("the sign-in changed in another tab");
    }
    if (current === null || current === token) return signOutExpired(token);
    res = await send(current);
    if (res.status === 401) {
      // A renewed token the API still refuses. The sign-out marker keeps the
      // next start from restoring it; ending the device session on the server
      // too (best effort) closes that for every other tab and device.
      assertNotOver();
      if (storedToken() === current) await signOutOnServer();
      return signOutExpired(current);
    }
  }
  if (!res.ok) throw await toError(res);
  renewAheadIfAging(await getToken().catch(() => token));
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

// Carries the HTTP status code alongside the (already user-facing) detail
// message, so a caller that needs to distinguish e.g. a 403 (permission
// denial -- an honest "you can't see this" message) from a 404 or a network
// failure (a generic "couldn't load" message) can do so without parsing
// `.message` text. Every existing call site keeps working unchanged: they
// only ever read `.message`, and this is still a plain `Error` to them.
export class ApiError extends Error {
  status: number;
  /** The parsed JSON body, when there was one (typed errors such as the
   *  OAuth completion's `{error, adminConsentUrl}` carry no `detail`). */
  body?: unknown;
  /** How many seconds to wait before trying again, from a `Retry-After`
   *  header in whole seconds (a 429); undefined without one. */
  retryAfter?: number;
  constructor(message: string, status: number, body?: unknown, retryAfter?: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
    if (retryAfter !== undefined) this.retryAfter = retryAfter;
  }
}

/** A `Retry-After` header's whole seconds; undefined for an HTTP date, a
 *  fraction, a negative number or anything else. */
export function retryAfterSeconds(header: string | null): number | undefined {
  if (header === null || !/^\d{1,9}$/.test(header.trim())) return undefined;
  return Number(header.trim());
}

/** A query's `retry`: a refusal (4xx -- gone, not yours, invalid) is final;
 *  only a server or network failure is tried again, up to three times. */
export function retryUnlessRefused(failures: number, error: unknown): boolean {
  return !(error instanceof ApiError && error.status >= 400 && error.status < 500) && failures < 3;
}

async function toError(res: Response): Promise<Error> {
  let detail: unknown;
  let body: unknown;
  try {
    body = await res.json();
    detail = (body as { detail?: unknown }).detail;
    if (detail === undefined && typeof (body as { error?: unknown }).error === "string") {
      detail = (body as { error: string }).error;
    }
  } catch {
    detail = res.statusText;
  }
  // A validation refusal's `detail` is a list of `{loc, msg}`: its first
  // message reads better than the list as JSON.
  if (Array.isArray(detail)) {
    const first = detail[0] as { msg?: unknown } | undefined;
    if (typeof first?.msg === "string") detail = first.msg;
  }
  return new ApiError(
    typeof detail === "string" ? detail : JSON.stringify(detail),
    res.status,
    body,
    retryAfterSeconds(res.headers.get("retry-after")),
  );
}

export const api = {
  /** `cache: "no-store"`: nothing of the answer may stay on the disk. */
  get: <T>(path: string, extra?: { cache?: RequestCache }) =>
    request<T>("GET", path, undefined, extra),
  post: <T>(path: string, body?: unknown) => request<T>("POST", path, body),
  put: <T>(path: string, body?: unknown) => request<T>("PUT", path, body),
  patch: <T>(path: string, body?: unknown) => request<T>("PATCH", path, body),
  delete: <T>(path: string) => request<T>("DELETE", path),
};

/** For the handful of routes with no session at all: `/auth/password/forgot`,
 *  `/auth/password/reset`, `/auth/email/confirm`. `request()` (and so every
 *  `api.*` method) opens with `getToken()`, which THROWS "not signed in" when
 *  nothing is stored -- exactly the state of somebody who followed a
 *  "forgot password" link because they cannot log in. Going through `api.post`
 *  here would mean the request never leaves the browser for that caller. These
 *  three are `unguarded` on the backend for the same reason (see `auth.py`):
 *  the mailed token (or nothing, for the forgot-password ask) IS the
 *  credential, so no bearer header belongs on the request in the first place. */
export async function publicPost<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(`${API_URL}${path}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw await toError(res);
  if (res.status === 204 || res.status === 202) return undefined as T;
  return (await res.json()) as T;
}

/** `/auth/sso/exchange` is a service_routers() route with NO `/api/v1`
 *  prefix (see oc8-enterprise's SAML SSO design spec §1) -- the one-time
 *  code IS the credential, same category as `publicPost`'s routes, but the
 *  URL needs `/api/v1` stripped back off `API_URL` first. */
const ROOT_API_URL = API_URL.replace(/\/api\/v1\/?$/, "");

export interface SsoExchangeResponse {
  token: string;
  /** True when `token` is a NARROW totp:challenge-scoped token rather than a
   *  session: the SSO callback must render the TOTP challenge instead of
   *  storing it. Same field the password login's own response carries for
   *  the same decision -- both screens branch on it identically. */
  requiresTotpCode?: boolean;
  /** True when `token` is a NARROW totp:enroll-scoped token: the member owes
   *  us an enrollment before any session exists. */
  requiresTotpEnrollment?: boolean;
}

export async function exchangeSsoCode(code: string): Promise<SsoExchangeResponse> {
  const res = await fetch(`${ROOT_API_URL}/auth/sso/exchange`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ code }),
  });
  if (!res.ok) throw await toError(res);
  return (await res.json()) as SsoExchangeResponse;
}

export interface SsoSamlConfig {
  enabled: boolean;
  idpEntityId: string;
  idpSsoUrl: string;
  defaultRoleId: string;
  emailAttribute: string;
  displayNameAttribute: string;
  spEntityId: string;
  acsUrl: string;
}

export interface SsoSamlConfigInput {
  metadataXml: string;
  defaultRoleId: string;
  emailAttribute?: string;
  displayNameAttribute?: string;
  enabled?: boolean;
}

export async function getSsoSamlConfig(): Promise<SsoSamlConfig | null> {
  const res = await fetch(`${API_URL}/sso/saml`, {
    headers: { authorization: `Bearer ${await getToken()}` },
  });
  if (!res.ok) throw await toError(res);
  return (await res.json()) as SsoSamlConfig | null;
}

export async function putSsoSamlConfig(input: SsoSamlConfigInput): Promise<SsoSamlConfig> {
  const res = await fetch(`${API_URL}/sso/saml`, {
    method: "PUT",
    headers: {
      "content-type": "application/json",
      authorization: `Bearer ${await getToken()}`,
    },
    body: JSON.stringify(input),
  });
  if (!res.ok) throw await toError(res);
  return (await res.json()) as SsoSamlConfig;
}

// ---- Company backup / restore -----------------------------------------------
// These three don't fit `api.*`: export returns a binary blob, and preview /
// restore send multipart/form-data (a file), not JSON. `BackupPreviewDTO` and
// `BackupRestoreResultDTO` mirror `oc8.api.v1.backup`'s Pydantic models
// field-for-field -- those two DTOs are plain `BaseModel`, not `CamelModel`,
// so the wire (and these types) stay snake_case on purpose.

export interface BackupTableCount {
  archive: number;
  current: number;
}

export interface BackupPreviewDTO {
  manifest: Record<string, unknown>;
  table_counts: Record<string, BackupTableCount>;
  has_secrets: boolean;
  problems: string[];
  /** Messenger links and own logins their member ended since the backup. */
  links_left_out: number;
  logins_left_out: number;
  /** Standing permissions somebody took back since. */
  permissions_left_out: number;
}

export interface BackupRestoreResultDTO {
  tables: Record<string, number>;
  secrets_restored: number;
  excluded: string[];
  directory_left_out: number;
  links_left_out: number;
  logins_left_out: number;
  /** Standing permissions somebody took back since. */
  permissions_left_out: number;
  /** Names of those who are in the organisation again and were not before. */
  members_back: string[];
  /** What was under way at the backup and came back as ended. */
  requests_expired: number;
  runs_ended: number;
}

export interface BackupExportResult {
  blob: Blob;
  filename: string;
}

export async function exportBackup(passphrase?: string): Promise<BackupExportResult> {
  const token = await getToken();
  const res = await fetch(`${API_URL}/backup/export`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      authorization: `Bearer ${token}`,
    },
    body: JSON.stringify({ passphrase: passphrase ?? null }),
  });
  if (!res.ok) throw await toError(res);
  const disposition = res.headers.get("content-disposition") ?? "";
  const match = /filename="?([^";]+)"?/i.exec(disposition);
  return { blob: await res.blob(), filename: match?.[1] ?? "backup.tar.gz" };
}

// A plain <img src="/api/v1/capas/x/icon"> can't carry the bearer token,
// so the Capas page fetches the image itself and turns it into an object
// URL -- same reason exportBackup() above fetches instead of linking.
// `null` means "this Capa declares no icon" (a 404), not an error.
export async function fetchCapaIcon(pluginId: string): Promise<Blob | null> {
  const token = await getToken();
  const res = await fetch(`${API_URL}/capas/${pluginId}/icon`, {
    headers: { authorization: `Bearer ${token}` },
  });
  if (res.status === 404) return null;
  if (!res.ok) throw await toError(res);
  return res.blob();
}

/** A catalogue system's icon (`GET /systems/{name}/icon`), installed or not;
 *  null when it has none. */
export async function fetchSystemIcon(name: string): Promise<Blob | null> {
  const token = await getToken();
  const res = await fetch(`${API_URL}/systems/${encodeURIComponent(name)}/icon`, {
    headers: { authorization: `Bearer ${token}` },
  });
  if (res.status === 404) return null;
  if (!res.ok) throw await toError(res);
  return res.blob();
}

// GET /files/{id} answers `Content-Disposition: attachment` with no filename
// (see files.py's download_file -- it never trusted the client-declared name
// for the header), so the caller supplies the filename it already knows from
// the owning FileAttachmentDTO/WorkspaceFileDTO rather than parsing one back
// out of the response.
export async function downloadFileAttachment(attachmentId: string): Promise<Blob> {
  const token = await getToken();
  const res = await fetch(`${API_URL}/files/${attachmentId}`, {
    headers: { authorization: `Bearer ${token}` },
  });
  if (!res.ok) throw await toError(res);
  return res.blob();
}

// A page image oc8 rendered of a held call's file (`GET /files/{id}/preview`):
// fetched with the token, like downloadFileAttachment, and shown as an
// object URL.
export async function fetchPreviewImage(attachmentId: string): Promise<Blob> {
  const token = await getToken();
  const res = await fetch(`${API_URL}/files/${attachmentId}/preview`, {
    headers: { authorization: `Bearer ${token}` },
  });
  if (!res.ok) throw await toError(res);
  return res.blob();
}

export async function previewBackup(file: File): Promise<BackupPreviewDTO> {
  const token = await getToken();
  const body = new FormData();
  body.append("file", file);
  const res = await fetch(`${API_URL}/backup/preview`, {
    method: "POST",
    headers: { authorization: `Bearer ${token}` },
    body,
  });
  if (!res.ok) throw await toError(res);
  return (await res.json()) as BackupPreviewDTO;
}

// ---- Batch runs ----------------------------------------------------------
// The sheet goes up as multipart (same shape as previewBackup) and the result
// files come back as blobs (same shape as exportBackup): neither can use `api.*`.

export async function uploadBatch(agentId: string, file: File, name?: string): Promise<unknown> {
  const token = await getToken();
  const body = new FormData();
  body.append("file", file);
  if (name) body.append("name", name);
  const res = await fetch(`${API_URL}/agents/${agentId}/batches`, {
    method: "POST",
    headers: { authorization: `Bearer ${token}` },
    body,
  });
  if (!res.ok) throw await toError(res);
  return res.json();
}

export interface BatchDownload {
  blob: Blob;
  filename: string;
}

/** The server sends an RFC 6266 pair: an ASCII `filename` fallback and the
 *  real name percent-encoded in `filename*`. Prefer the latter. */
function batchFilename(res: Response, fallback: string): string {
  const disposition = res.headers.get("content-disposition") ?? "";
  const star = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
  if (star?.[1]) {
    try {
      return decodeURIComponent(star[1]);
    } catch {
      // fall through to the ASCII name
    }
  }
  return /filename="?([^";]+)"?/i.exec(disposition)?.[1] ?? fallback;
}

async function fetchBatchFile(path: string, fallback: string): Promise<BatchDownload> {
  const token = await getToken();
  const res = await fetch(`${API_URL}${path}`, { headers: { authorization: `Bearer ${token}` } });
  if (!res.ok) throw await toError(res);
  return { blob: await res.blob(), filename: batchFilename(res, fallback) };
}

export function downloadBatch(
  agentId: string,
  batchId: string,
  format: "xlsx" | "csv",
): Promise<BatchDownload> {
  return fetchBatchFile(
    `/agents/${agentId}/batches/${batchId}/download?format=${format}`,
    `batch-results.${format}`,
  );
}

/** A for-each stage's whole table (`flow:view` suffices). */
export function downloadFlowStageTable(
  runId: string,
  stageId: string,
  format: "xlsx" | "csv",
): Promise<BatchDownload> {
  return fetchBatchFile(
    `/flow-runs/${encodeURIComponent(runId)}/stages/${encodeURIComponent(stageId)}/table?format=${format}`,
    `flow-table.${format}`,
  );
}

/** The uploaded sheet itself; a 404 `source_missing` when it is gone. */
export function downloadBatchSource(agentId: string, batchId: string): Promise<BatchDownload> {
  return fetchBatchFile(`/agents/${agentId}/batches/${batchId}/source`, "source");
}

export async function restoreBackup(
  file: File,
  confirmName: string,
  passphrase?: string,
): Promise<BackupRestoreResultDTO> {
  const token = await getToken();
  const body = new FormData();
  body.append("file", file);
  body.append("confirm_name", confirmName);
  if (passphrase) body.append("passphrase", passphrase);
  const res = await fetch(`${API_URL}/backup/restore`, {
    method: "POST",
    headers: { authorization: `Bearer ${token}` },
    body,
  });
  if (!res.ok) throw await toError(res);
  return (await res.json()) as BackupRestoreResultDTO;
}

// ---- Chat attachments --------------------------------------------------
// Same multipart shape as previewBackup/restoreBackup above: a File goes
// through FormData, never JSON, so this can't go through `api.*` either --
// no `content-type` header is set, letting the browser fill in the
// multipart boundary itself.

export interface FileAttachmentDTO {
  id: string;
  filename: string;
  contentType: string;
  sizeBytes: number;
  isImage: boolean;
  createdAt: string;
  /** An audio chat file's transcription (null/absent for any other file):
   *  it runs in the background after the upload. */
  transcription?: "transcribing" | "done" | "failed" | null;
  /** Why a failed one has no transcript: a code the chip words itself, and
   *  the server's own sentence as the fallback. */
  transcriptionNoteCode?: string | null;
  transcriptionNote?: string | null;
}

/** Mirrors `_MAX_BYTES` in `backend/src/oc8/api/v1/files.py`. The server's
 * check is the authoritative one -- this exists so a 200 MB video fails in
 * the same instant it is picked, instead of after uploading all of it just
 * to be told 413. Never treat it as a security boundary. */
export const MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024;

/** The chat attachment types, mirroring `ALLOWED_CONTENT_TYPES` in
 * `backend/src/oc8/storage/attachments.py` (minus `text/html`, which the
 * composer does not offer). One list for the file picker's `accept` and for
 * dropped and pasted files, so no path lets through what another refuses.
 * Like the size cap, a convenience -- the server decides. */
export const ATTACHMENT_CONTENT_TYPES = [
  "application/pdf",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  "text/csv",
  "text/plain",
  "text/markdown",
  "image/png",
  "image/jpeg",
  "image/gif",
  "image/webp",
  // Audio, transcribed after the upload (`AUDIO_CONTENT_TYPES`). No video:
  // an .mp4 or .webm a browser calls video/* is refused; one it calls audio/*
  // or gives no type is taken.
  "audio/mpeg",
  "audio/mp3",
  "audio/mp4",
  "audio/x-m4a",
  "audio/m4a",
  "audio/ogg",
  "audio/webm",
  "audio/wav",
  "audio/x-wav",
  "audio/wave",
  "audio/flac",
  "audio/x-flac",
  "audio/aac",
  "audio/amr",
  // Other names for the same types; the server stores the canonical one.
  "audio/opus",
  "audio/x-aac",
  "audio/vnd.wave",
] as const;

export const ATTACHMENT_EXTENSIONS = [
  ".pdf",
  ".docx",
  ".xlsx",
  ".pptx",
  ".csv",
  ".txt",
  ".md",
  ".png",
  ".jpg",
  ".jpeg",
  ".gif",
  ".webp",
  ".mp3",
  ".m4a",
  ".ogg",
  ".oga",
  ".opus",
  ".wav",
  ".flac",
  ".aac",
  ".amr",
  // A browser's own recordings; a declared video/* type is still refused.
  ".mp4",
  ".webm",
  ".weba",
] as const;

/** For `<input type="file" accept>`. */
export const ATTACHMENT_ACCEPT = [...ATTACHMENT_EXTENSIONS, ...ATTACHMENT_CONTENT_TYPES].join(",");

/** Whether `file` is a type the chat accepts. A declared MIME type decides
 * when there is one the browser knows; otherwise the extension does (some
 * systems report `.md` or `.csv` with an empty or generic type). */
/** Types a browser sends when it does not know: the extension decides. */
const GENERIC_TYPES = ["application/octet-stream", "binary/octet-stream"];

export function isAllowedAttachment(file: { name: string; type: string }): boolean {
  const type = file.type.toLowerCase();
  if ((ATTACHMENT_CONTENT_TYPES as readonly string[]).includes(type)) return true;
  if (type && !GENERIC_TYPES.includes(type)) return false;
  const dot = file.name.lastIndexOf(".");
  const ext = dot >= 0 ? file.name.slice(dot).toLowerCase() : "";
  return (ATTACHMENT_EXTENSIONS as readonly string[]).includes(ext);
}

export async function uploadChatAttachment(
  sessionId: string,
  file: File,
): Promise<FileAttachmentDTO> {
  const token = await getToken();
  const body = new FormData();
  body.append("file", file);
  const res = await fetch(`${API_URL}/chat/sessions/${sessionId}/attachments`, {
    method: "POST",
    headers: { authorization: `Bearer ${token}` },
    body,
  });
  if (!res.ok) throw await toError(res);
  return (await res.json()) as FileAttachmentDTO;
}

/** A file's metadata without its bytes (GET /files/{id}/status): what an
 *  audio file's chip polls while it is transcribed. */
export function fetchAttachmentStatus(id: string): Promise<FileAttachmentDTO> {
  return api.get<FileAttachmentDTO>(`/files/${id}/status`);
}

/** One dictation (POST /chat/audio/transcribe): the text is for the composer,
 *  nothing is sent. Multipart like the upload above, so not `api.*`. */
export async function transcribeChatAudio(
  sessionId: string,
  recording: Blob,
): Promise<{ text: string }> {
  const token = await getToken();
  const body = new FormData();
  const ext = recording.type.includes("mp4")
    ? "m4a"
    : recording.type.includes("ogg")
      ? "ogg"
      : "webm";
  body.append("file", recording, `dictation.${ext}`);
  body.append("session_id", sessionId);
  const res = await fetch(`${API_URL}/chat/audio/transcribe`, {
    method: "POST",
    headers: { authorization: `Bearer ${token}` },
    body,
  });
  if (!res.ok) throw await toError(res);
  return (await res.json()) as { text: string };
}

/** An answer read aloud (audio/mpeg), fetched with the bearer token: an
 *  `<audio src>` could not send it. */
export async function fetchAnswerSpeech(
  sessionId: string,
  messageId: string,
  signal: AbortSignal,
): Promise<Blob> {
  const token = await getToken();
  const res = await fetch(
    `${API_URL}/chat/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/speech`,
    { method: "POST", headers: { authorization: `Bearer ${token}` }, signal },
  );
  if (!res.ok) throw await toError(res);
  return res.blob();
}

// Same shape as uploadChatAttachment above, but for the agent Instructions
// tab's own "Attached files" section (owner_type="agent_instructions" on the
// backend rather than "chat_message").
export async function uploadInstructionFile(
  agentId: string,
  file: File,
): Promise<FileAttachmentDTO> {
  const token = await getToken();
  const body = new FormData();
  body.append("file", file);
  const res = await fetch(`${API_URL}/agents/${agentId}/instruction-files`, {
    method: "POST",
    headers: { authorization: `Bearer ${token}` },
    body,
  });
  if (!res.ok) throw await toError(res);
  return (await res.json()) as FileAttachmentDTO;
}

// A plain JSON GET, unlike the multipart calls above -- goes through the
// normal `api.get` helper.
export function listInstructionFiles(agentId: string): Promise<FileAttachmentDTO[]> {
  return api.get<FileAttachmentDTO[]>(`/agents/${agentId}/instruction-files`);
}

// Owner-type-agnostic: `DELETE /files/{id}` (Task 6) works on either a chat
// attachment or an instruction file, so this one function serves both --
// only the Instructions tab actually calls it yet.
export function deleteFile(fileId: string): Promise<void> {
  return api.delete<void>(`/files/${fileId}`);
}

// ---- Capa export -------------------------------------------------------
// Same shape as backup export/preview above: `POST /capas/export` returns
// either a JSON preview (dry_run) or a binary ZIP, so it can't go through
// `api.*`. `CapaExportPreviewItem`/`CapaExportPreviewResult` mirror
// `oc8.api.v1.capas`'s `CapaExportPreviewItem`/`CapaExportPreviewResponse` --
// those are plain `BaseModel`, not `CamelModel`, so the wire (and these
// types) stay snake_case on purpose, same as the backup DTOs above.

export interface CapaExportItemInput {
  // Mirrors `CapaExportItem.kind`'s `Literal` in `oc8.api.v1.capas` --
  // "tool_pack" is a custom-MCP-wizard capa's OWN current manifest
  // (`build_tool_pack_export`), not reconstructed from department/agent/
  // skill DB rows the way the other three kinds are.
  kind: "department" | "agent" | "skill" | "tool_pack";
  id: string;
  name: string;
  version: string;
  summary: string;
}

export interface CapaExportPreviewItem {
  folder_name: string;
  manifest_toml: string;
  warnings: string[];
  extra_files: Record<string, string>;
}

export interface CapaExportPreviewResult {
  items: CapaExportPreviewItem[];
  errors: string[];
}

export async function previewCapaExport(
  items: CapaExportItemInput[],
): Promise<CapaExportPreviewResult> {
  const token = await getToken();
  const res = await fetch(`${API_URL}/capas/export`, {
    method: "POST",
    headers: { "content-type": "application/json", authorization: `Bearer ${token}` },
    body: JSON.stringify({ items, dry_run: true }),
  });
  if (!res.ok) throw await toError(res);
  return (await res.json()) as CapaExportPreviewResult;
}

export async function downloadCapaExport(
  items: CapaExportItemInput[],
): Promise<{ blob: Blob; filename: string }> {
  const token = await getToken();
  const res = await fetch(`${API_URL}/capas/export`, {
    method: "POST",
    headers: { "content-type": "application/json", authorization: `Bearer ${token}` },
    body: JSON.stringify({ items, dry_run: false }),
  });
  if (!res.ok) throw await toError(res);
  const disposition = res.headers.get("content-disposition") ?? "";
  const match = /filename="?([^";]+)"?/i.exec(disposition);
  return { blob: await res.blob(), filename: match?.[1] ?? "capa-export.zip" };
}

export { API_URL, getToken };

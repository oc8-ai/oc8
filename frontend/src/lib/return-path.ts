// Where a person was when their session ended, so signing in again takes them
// back there instead of to the dashboard. Kept in sessionStorage: it survives
// the reload and an identity provider's redirect in the same tab, and no other.

const KEY = "oc8-return-to";

/** The company overview, where the word searched for is in the address: it may
 *  name a customer, and the next to sign in may be somebody else. */
const isOverview = (pathname: string) => /^\/overview(\/|$)/.test(pathname);

function isOwnPage(path: string): boolean {
  return path.startsWith("/") && !path.startsWith("//") && !path.startsWith("/login");
}

export function rememberReturnPath(pathname: string, search: string): void {
  if (!isOwnPage(pathname)) return;
  try {
    window.sessionStorage.setItem(KEY, isOverview(pathname) ? pathname : `${pathname}${search}`);
  } catch {
    // Storage blocked: the sign-in just goes home.
  }
}

/** The remembered page, cleared as it is read; "/" when there is none. */
export function takeReturnPath(): string {
  try {
    const path = window.sessionStorage.getItem(KEY);
    window.sessionStorage.removeItem(KEY);
    return path && isOwnPage(path) ? path : "/";
  } catch {
    return "/";
  }
}

export function forgetReturnPath(): void {
  try {
    window.sessionStorage.removeItem(KEY);
  } catch {
    // Storage blocked: nothing was remembered.
  }
}

/** Takes what was searched for out of the address and this history entry. */
export function dropSearchedWord(): void {
  const { pathname, search } = window.location;
  if (search && isOverview(pathname)) {
    window.history.replaceState(window.history.state, "", pathname);
  }
}

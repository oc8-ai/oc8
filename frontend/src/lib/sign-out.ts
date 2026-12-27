import { toast } from "sonner";

import {
  endLocalSession,
  hasCommunitySession,
  logoutCommunity,
  logoutDev,
  rememberPerson,
  signOutOnServer,
} from "./api";
import { getPushSubscriptionStatus, unsubscribeFromPush } from "./push-notifications";

/** Hand this device's push subscription back before the session ends.
 *
 *  A `pushManager` subscription belongs to the DEVICE, not to whoever happens
 *  to be signed in -- on a shared browser the next person's sign-in produces
 *  the very same subscription. Left behind, it keeps delivering the previous
 *  operator's approval titles to a machine they may have walked away from.
 *
 *  Never allowed to fail loudly: an offline device, a stopped server, or a
 *  browser that refuses must not be able to trap someone in a session they
 *  asked to leave. */
async function revokePushOnSignOut(): Promise<void> {
  try {
    const subscription = await getPushSubscriptionStatus();
    if (subscription) await unsubscribeFromPush(subscription);
  } catch {
    // Signing out wins -- see above.
  }
}

// How long the "not confirmed" notice is readable before the page reloads.
const NOTICE_MS = 2500;

let inFlight: Promise<void> | null = null;

async function run(t: (en: string, de: string) => string): Promise<void> {
  // Every wait below is long enough for somebody else to sign in in another tab.
  // That session is not the one this click was about: only this page goes.
  const isSomebodyElse = rememberPerson();
  await revokePushOnSignOut();
  if (isSomebodyElse()) {
    window.location.reload();
    return;
  }
  // Community mode is checked first, mirroring api.ts's own 401-handling
  // precedence: clearing the wrong key left the community token in place, so
  // "Sign out" reloaded straight back into the same authenticated session.
  if (hasCommunitySession()) {
    // End this device's remembered session on the server first: it only needs
    // the cookie, and the cookie would otherwise sign the next start in again.
    // Waits for the server for at most 3 seconds.
    const confirmed = await signOutOnServer();
    if (isSomebodyElse()) {
      window.location.reload();
      return;
    }
    // Whatever it answered, the device is signed out from this moment: the
    // marker is set and the token gone BEFORE any notice or wait, so a tab
    // closed now is not signed back in, and no query runs under the old token.
    endLocalSession();
    if (!confirmed) {
      toast.warning(
        t(
          "We couldn't confirm the sign-out with the server – you're signed out on this device.",
          "Abmeldung auf dem Server nicht bestätigt – auf diesem Gerät bist du abgemeldet.",
        ),
      );
      await new Promise((resolve) => setTimeout(resolve, NOTICE_MS));
    }
    // Owns its own reload/SSO-redirect -- see its doc comment in api.ts. A
    // reload here would race a pending SSO redirect and silently cancel it.
    await logoutCommunity({ ended: true });
  } else {
    logoutDev();
    window.location.reload();
  }
}

/** Every user-initiated sign-out of this device (the shell's button, the
 *  profile's "sign out on all devices"). One run at a time: a second click
 *  while the first waits on the server does nothing. */
export function signOutLocally(t: (en: string, de: string) => string): Promise<void> {
  inFlight ??= run(t).finally(() => {
    inFlight = null;
  });
  return inFlight;
}

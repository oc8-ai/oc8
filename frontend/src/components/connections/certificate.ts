// What the certificate panel keys on, kept apart from the components so the
// panel's module exports components only (fast refresh). Product-neutral:
// driven by the login's grant type, never by a provider name.
import type { AppLogin } from "@/lib/hooks";

/** The grant type of a login that signs in with a certificate. */
export const CERTIFICATE_GRANT = "client_certificate";
/** The setup value core's provisioning reads to pick the sign-in method
 *  (`oauth/provisioning.py`), and the option that asks for a certificate. */
export const AUTH_METHOD_FIELD = "auth_method";
export const AUTH_METHOD_CERTIFICATE = "certificate";

/** A certificate login that has not been proven yet: the panel is due. */
export function awaitsCertificate(login: AppLogin | null | undefined): login is AppLogin {
  return (
    !!login &&
    login.grantType === CERTIFICATE_GRANT &&
    login.status !== "active" &&
    !!login.certificatePem
  );
}

import { useMemo } from "react";
import { type Connection, useMyConnections } from "@/lib/connections";
import { useMay } from "@/lib/governance-hooks";
import { type CredentialDTO, useCredentials } from "@/lib/hooks";

export type LoginOwner = "me" | "organisation";

/** What a login of one service is: a credential of a type, or a sign-in with
 *  a provider. `integration` names the capa, for connecting a new one. */
export interface LoginService {
  integration: string | null;
  kind: "credential" | "oauth" | string;
  credentialType: string | null;
  provider: string | null;
}

export interface LoginOption {
  id: string;
  label: string;
  owner: LoginOwner;
}

function ownUsable(c: Connection, service: LoginService): boolean {
  if (c.owner !== "me") return false;
  if (service.kind === "oauth") {
    return (
      c.kind === "oauth" &&
      c.provider === service.provider &&
      c.status === "active" &&
      c.grantType !== "device_code"
    );
  }
  return (
    c.kind === "credential" &&
    c.credentialType === service.credentialType &&
    c.status !== "failed" &&
    !(c.incomplete && c.incomplete.length > 0)
  );
}

/** Whether an organisation login serves `departmentId`: enabled for it or
 *  for every department (what the runtime accepts without an administrator). */
export function enabledFor(cred: CredentialDTO, departmentId: string): boolean {
  return !!cred.allDepartments || (cred.departmentIds ?? []).includes(departmentId);
}

/** The logins a hire into `departmentId` may use for `service`, from the
 *  person's own logins (`mine`) and the organisation's (`org`, null when the
 *  person may not see them): the person's own first. An organisation login
 *  must be enabled for the department -- in a personal department always,
 *  elsewhere unless an administrator (who may bind any) is hiring. */
export function loginOptionsFrom(
  service: LoginService,
  {
    mine,
    org,
    departmentId,
    personal,
    organisationOnly = false,
    isAdmin,
  }: {
    mine: Connection[] | undefined;
    org: CredentialDTO[] | null | undefined;
    departmentId: string;
    personal: boolean;
    organisationOnly?: boolean;
    isAdmin: boolean;
  },
): LoginOption[] {
  const own = (!organisationOnly && Array.isArray(mine) ? mine : [])
    .filter((c) => ownUsable(c, service))
    .map((c) => ({ id: c.id, label: c.accountLabel, owner: "me" as const }));
  const orgWanted = service.kind !== "oauth" && !!service.credentialType;
  const shared = (orgWanted && Array.isArray(org) ? org : [])
    .filter((c) => c.credentialType === undefined || c.credentialType === service.credentialType)
    .filter((c) => (personal || !isAdmin ? enabledFor(c, departmentId) : true))
    .map((c) => ({ id: c.id, label: c.name, owner: "organisation" as const }));
  return [...own, ...shared];
}

/** The logins a hire into `departmentId` may use for `service` (see
 *  `loginOptionsFrom`). */
export function useLoginOptions(
  service: LoginService,
  {
    departmentId,
    personal,
    organisationOnly = false,
  }: {
    departmentId: string;
    personal: boolean;
    /** Leave the person's own logins out: a hire that binds only what the
     *  organisation set up for the department. */
    organisationOnly?: boolean;
  },
): LoginOption[] {
  const may = useMay();
  const isAdmin = may("integration:manage");
  const { data: mine } = useMyConnections();
  const orgWanted = service.kind !== "oauth" && !!service.credentialType && may("secret:view");
  const { data: org } = useCredentials(service.credentialType ?? undefined, orgWanted);
  return useMemo(
    () =>
      loginOptionsFrom(service, {
        mine,
        org: orgWanted ? org : null,
        departmentId,
        personal,
        organisationOnly,
        isAdmin,
      }),
    [mine, org, orgWanted, service, personal, organisationOnly, isAdmin, departmentId],
  );
}

/** Whether a hire into `departmentId` has a login to reuse for a credential
 *  type: the same options `LoginSelect` offers, for every type at once. */
export function useHasLogin({
  departmentId,
  personal,
  enabled = true,
}: {
  departmentId: string;
  personal: boolean;
  enabled?: boolean;
}): (credentialType: string | null) => boolean {
  const may = useMay();
  const isAdmin = may("integration:manage");
  const { data: mine } = useMyConnections();
  const orgWanted = enabled && may("secret:view");
  const { data: org } = useCredentials(undefined, orgWanted);
  return (credentialType) =>
    !!credentialType &&
    loginOptionsFrom(
      { integration: null, kind: "credential", credentialType, provider: null },
      { mine, org: orgWanted ? org : null, departmentId, personal, isAdmin },
    ).length > 0;
}

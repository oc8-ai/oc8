import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "@tanstack/react-router";
import { Plug, Plus, Search } from "lucide-react";
import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { CustomMcpWizard } from "@/components/custom-mcp-wizard";
import { ConnectSystemButton } from "@/components/systems/connect-system-button";
import { OwnSources } from "@/components/world/own-sources";
import { notesStayText } from "@/components/world/own-texts";
import { WorldSources } from "@/components/world/world-source-card";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useConfirm } from "@/hooks/use-confirm";
import {
  type Connection,
  type Integration,
  type Owner,
  type TEAMS_CHATS,
  OAuthCompleteError,
  connectionStateOf,
  isCredentialInUse,
  useAdminConsentUrl,
  useCompleteOAuth,
  useDisconnect,
  useIntegrations,
  useMemberConnections,
  useMyConnections,
  useOrganisationConnections,
  useTestConnection,
} from "@/lib/connections";
import { useMay } from "@/lib/governance-hooks";
import { useCredentialTypes, useCredentials, useEnablePlugin } from "@/lib/hooks";
import { connectFailureText } from "@/lib/failure-text";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import { useOwnSources } from "@/lib/world-own-api";
import { ConnectDialog } from "./connect-dialog";
import { ConnectionRow, RowList, UsageBadge } from "./connection-row";
import { NewConnectionDialog } from "./new-connection-dialog";
import { IntegrationIcon } from "./integration-icon";
import { MemberConnections } from "./member-connections";
import {
  CreateCredentialDialog,
  LoginDepartmentsDialog,
  OrganisationCredentials,
} from "./organisation-credentials";
import { ReturnError } from "./return-error";
import {
  checkErrorText,
  checkOkText,
  dataSourceBlockText,
  inUseDescription,
  incompleteText,
  isBroken,
  providerName,
  shortDate,
  usedByText,
} from "./texts";

export const CONNECTIONS_TABS = ["mine", "organisation", "members"] as const;
export type ConnectionsTab = (typeof CONNECTIONS_TABS)[number];

export interface ConnectionsSearch {
  /** The OAuth callback's one-time id, exchanged via `POST /oauth/{provider}/complete`. */
  pending?: string;
  error?: string;
  provider?: string;
  connect?: string;
  /** The administrator's open tab; "mine" when absent. */
  tab?: ConnectionsTab;
}

interface DialogState {
  integration: string;
  owner: Owner;
  editCredentialId?: string;
  preselect?: typeof TEAMS_CHATS;
}

/** What the OAuth return left to show, captured once (the URL is cleaned). */
type ReturnState =
  | { kind: "none" }
  | { kind: "completing" }
  | { kind: "connected"; accountLabel: string }
  | { kind: "error"; code: string; adminConsentUrl: string | null };

function initialReturn(search: ConnectionsSearch): ReturnState {
  if (search.error) return { kind: "error", code: search.error, adminConsentUrl: null };
  if (search.pending) return { kind: "completing" };
  return { kind: "none" };
}

/** The page carries a one-time id in its first URL: while it is open, no
 *  request or link may pass the address on as a Referer. */
function useNoReferrer() {
  useEffect(() => {
    const meta = document.createElement("meta");
    meta.name = "referrer";
    meta.content = "no-referrer";
    document.head.prepend(meta);
    return () => meta.remove();
  }, []);
}

export function ConnectionsPage({
  search,
  onConsumeSearch,
  onTabChange,
}: {
  search: ConnectionsSearch;
  onConsumeSearch: () => void;
  /** Puts the chosen tab into the URL, so a link opens the same tab. */
  onTabChange: (tab: ConnectionsTab) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const may = useMay();
  const isAdmin = may("integration:manage");
  // Making an installed plugin available enables it: the backend's enable
  // needs plugin:manage, so only offer it to whoever holds that.
  const mayEnable = may("plugin:manage");
  const { confirm, ConfirmDialog } = useConfirm();
  const [customOpen, setCustomOpen] = useState(false);
  // The "New connection" picker, and a plain credential type picked in it.
  const [pickerOpen, setPickerOpen] = useState(false);
  const [plainType, setPlainType] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [departmentsOf, setDepartmentsOf] = useState<Connection | null>(null);
  useNoReferrer();
  // Captured once: the URL is cleaned right away, and a refetch must not
  // close what the return or a call to action opened.
  const [returned, setReturned] = useState<ReturnState>(() => initialReturn(search));
  const [dialog, setDialog] = useState<DialogState | null>(() =>
    search.connect ? { integration: search.connect, owner: "me" } : null,
  );
  const complete = useCompleteOAuth();
  // Latched: StrictMode's second effect run and every re-render must never
  // post the one-time id twice.
  const started = useRef(false);
  useEffect(() => {
    if (started.current) return;
    started.current = true;
    if (search.pending || search.error || search.connect) onConsumeSearch();
    // A reported error wins: the pending id is then never posted.
    if (!search.pending || search.error) return;
    const provider = search.provider;
    if (provider !== "microsoft" && provider !== "google") {
      setReturned({ kind: "error", code: "provider_error", adminConsentUrl: null });
      return;
    }
    complete.mutateAsync({ provider, pending: search.pending }).then(
      (connection) => setReturned({ kind: "connected", accountLabel: connection.accountLabel }),
      (err: unknown) =>
        setReturned(
          err instanceof OAuthCompleteError
            ? { kind: "error", code: err.code, adminConsentUrl: err.adminConsentUrl }
            : { kind: "error", code: "exchange_failed", adminConsentUrl: null },
        ),
    );
  }, [search, onConsumeSearch, complete]);

  // A call to action followed while the page is already open (same
  // instance): open its assistant once per request, then clean the URL. The
  // first one was taken over by the state initialiser above.
  const handledConnect = useRef(search.connect);
  useEffect(() => {
    if (!search.connect) {
      handledConnect.current = undefined;
      return;
    }
    if (handledConnect.current === search.connect) return;
    handledConnect.current = search.connect;
    setDialog({ integration: search.connect, owner: "me" });
    onConsumeSearch();
  }, [search.connect, onConsumeSearch]);

  // A `?error=admin_consent_required` from the callback carries no link:
  // fetch the one the IT administrator opens.
  const needsConsentUrl =
    returned.kind === "error" &&
    returned.code === "admin_consent_required" &&
    !returned.adminConsentUrl;
  const consentUrl = useAdminConsentUrl(needsConsentUrl);

  const integrations = useIntegrations();
  const mine = useMyConnections();
  const org = useOrganisationConnections(isAdmin);
  const members = useMemberConnections(isAdmin);
  const disconnect = useDisconnect();
  const { data: ownSources } = useOwnSources();
  const test = useTestConnection();
  const enable = useEnablePlugin();
  const credentialTypes = useCredentialTypes();
  // Only to know whether the organisation list has plain credentials too.
  const credentialsAll = useCredentials(undefined, isAdmin && may("secret:view"));

  const available = (integrations.data ?? []).filter((i) => i.available);
  const notYetAvailable = (integrations.data ?? []).filter((i) => !i.available);
  const byName = new Map((integrations.data ?? []).map((i) => [i.name, i] as const));
  const integrationTypes = (integrations.data ?? []).flatMap((i) =>
    i.credentialType ? [i.credentialType] : [],
  );
  const integrationList = integrations.data;
  const labelOf = useCallback(
    (c: Connection) =>
      (c.integration ? integrationList?.find((i) => i.name === c.integration)?.label : undefined) ||
      providerName(c.provider) ||
      c.credentialType ||
      "",
    [integrationList],
  );
  const orgRows = org.data ?? [];
  const memberRows = members.data ?? [];
  const tab: ConnectionsTab = isAdmin ? (search.tab ?? "mine") : "mine";

  // Of the caller's own accounts: one whose appointments or mails Oscar could read.
  const wasRead = (c: Connection) =>
    ownSources?.some((one) => one.connectionId === c.id && one.state !== "offered");
  const revoke = async (c: Connection, who: string | null) => {
    const ok = await confirm({
      title: who
        ? t("Revoke this connection?", "Verbindung widerrufen?")
        : t("Disconnect?", "Verbindung trennen?"),
      description: who
        ? t(
            `${who} loses this connection (${c.accountLabel}). Access is revoked at the provider too.`,
            `${who} verliert diese Verbindung (${c.accountLabel}). Der Zugriff wird auch beim Anbieter widerrufen.`,
          )
        : [
            t(
              `Agents can then no longer use ${c.accountLabel}.`,
              `Agenten können ${c.accountLabel} dann nicht mehr nutzen.`,
            ),
            ...(wasRead(c) ? [notesStayText(t)] : []),
          ].join(" "),
      confirmLabel: who ? t("Revoke", "Widerrufen") : t("Disconnect", "Trennen"),
      cancelLabel: t("Cancel", "Abbrechen"),
    });
    if (!ok) return;
    const failed = () =>
      toast.error(
        t(
          "That did not work. Please try again.",
          "Das hat nicht geklappt. Bitte versuch es erneut.",
        ),
      );
    try {
      await disconnect.mutateAsync(c);
      toast.success(t("Done.", "Erledigt."));
    } catch (err: unknown) {
      if (!isCredentialInUse(err)) return failed();
      // A data source reads it: no "remove anyway" -- the server refuses
      // that too. Say which, and where to change it.
      const blocked = dataSourceBlockText(t, c.accountLabel, c.usedBy);
      if (blocked) return void toast.error(blocked);
      // A login still in use: say by what, and remove it only on a second yes.
      const anyway = await confirm({
        title: t("Still in use", "Wird noch genutzt"),
        description: inUseDescription(t, c.accountLabel, c.usedBy),
        confirmLabel: t("Delete anyway", "Trotzdem löschen"),
        cancelLabel: t("Cancel", "Abbrechen"),
      });
      if (!anyway) return;
      try {
        await disconnect.mutateAsync({ ...c, force: true });
        toast.success(t("Done.", "Erledigt."));
      } catch {
        failed();
      }
    }
  };

  const runTest = async (c: Connection) => {
    try {
      const result = await test.mutateAsync(c.id);
      if (result.ok) toast.success(checkOkText(result, t));
      else toast.error(checkErrorText(result, t));
    } catch {
      toast.error(
        t(
          "The test failed. Please try again.",
          "Der Test ist fehlgeschlagen. Bitte versuch es erneut.",
        ),
      );
    }
  };

  const makeAvailable = async (i: Integration, then?: () => void) => {
    try {
      await enable.mutateAsync({ pluginId: i.capaId, grantedPermissions: i.permissions ?? [] });
      toast.success(t(`${i.label} is available.`, `${i.label} ist verfügbar.`));
      then?.();
    } catch (err: unknown) {
      toast.error(
        connectFailureText(
          err,
          t,
          t(
            "That did not work. Please try again.",
            "Das hat nicht geklappt. Bitte versuch es erneut.",
          ),
        ),
      );
    }
  };

  const open = (
    integration: string,
    owner: Owner,
    more: Pick<DialogState, "editCredentialId" | "preselect"> = {},
  ) => setDialog({ integration, owner, ...more });

  // A login with a password is changed, one with a provider signed in anew.
  const reconnectOwn = (integration: string, id: string | null, preselect?: typeof TEAMS_CHATS) => {
    const login = mine.data?.find((c) => c.id === id);
    open(
      integration,
      "me",
      login?.kind === "credential" ? { editCredentialId: login.id } : { preselect },
    );
  };

  const owner: Owner = tab === "organisation" ? "organisation" : "me";
  const matches = (c: Connection) => {
    const q = query.trim().toLowerCase();
    return !q || `${c.accountLabel} ${labelOf(c)}`.toLowerCase().includes(q);
  };
  const plainTypes = (credentialTypes.data ?? []).filter(
    (ty) => !integrationTypes.includes(ty.name),
  );

  const mineList = (
    <ConnectionList
      rows={(mine.data ?? []).filter(matches)}
      loading={mine.isLoading}
      byName={byName}
      labelOf={labelOf}
      lang={lang}
      empty={
        query
          ? t("No connection matches your search.", "Keine Verbindung passt zu deiner Suche.")
          : t(
              "No connection of your own yet. Add one with “New connection”.",
              "Noch keine eigene Verbindung. Lege eine mit „Neue Verbindung“ an.",
            )
      }
      onEdit={(c) => open(c.integration as string, "me", { editCredentialId: c.id })}
      onReconnect={(c) => open(c.integration as string, "me")}
      onTest={runTest}
      onRemove={(c) => revoke(c, null)}
    />
  );

  const plainCount = (credentialsAll.data ?? []).filter(
    (c) => !integrationTypes.includes(c.credentialType),
  ).length;
  const toolbar = (
    <div className="flex w-full items-center gap-2 sm:w-auto">
      <label className="relative min-w-0 flex-1 sm:w-64 sm:flex-none">
        <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
        <input
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={t("Search connections …", "Verbindungen durchsuchen …")}
          aria-label={t("Search connections", "Verbindungen durchsuchen")}
          className="h-9 w-full rounded-md border border-border bg-background/40 pl-8 pr-3 text-sm outline-none focus:border-primary/50"
        />
      </label>
      <ConnectSystemButton />
      <Button size="sm" variant="outline" onClick={() => setPickerOpen(true)}>
        <Plus />
        {t("New connection", "Neue Verbindung")}
      </Button>
    </div>
  );

  return (
    <div className="space-y-4">
      {returned.kind === "completing" && (
        <p
          role="status"
          className="rounded-md border border-border px-4 py-3 text-sm text-muted-foreground"
        >
          {t("Finishing the connection …", "Verbindung wird abgeschlossen …")}
        </p>
      )}
      {returned.kind === "connected" && (
        <p role="status" className="rounded-md border border-border px-4 py-3 text-sm">
          {t(`Connected as ${returned.accountLabel}.`, `Verbunden als ${returned.accountLabel}.`)}
        </p>
      )}
      {returned.kind === "error" && (
        <div className="rounded-md border border-border px-4 py-3">
          <ReturnError
            code={returned.code}
            adminConsentUrl={returned.adminConsentUrl ?? consentUrl.data?.url ?? null}
          />
        </div>
      )}

      {isAdmin ? (
        <Tabs value={tab} onValueChange={(next) => onTabChange(next as ConnectionsTab)}>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <TabsList aria-label={t("Connections", "Verbindungen")}>
              <TabsTrigger value="mine">{t("Mine", "Meine")}</TabsTrigger>
              <TabsTrigger value="organisation">{t("Organisation", "Organisation")}</TabsTrigger>
              <TabsTrigger value="members">
                {t(`Members (${memberRows.length})`, `Mitglieder (${memberRows.length})`)}
              </TabsTrigger>
            </TabsList>
            {tab !== "members" && toolbar}
          </div>
          <TabsContent value="mine" className="mt-3 space-y-4">
            <OwnSources connections={mine.data} onReconnect={reconnectOwn} />
            <Panel className="px-4 py-1">{mineList}</Panel>
          </TabsContent>
          <TabsContent value="organisation" className="mt-3 space-y-4">
            <WorldSources />
            <Panel className="px-4 py-1">
              <ConnectionList
                rows={orgRows.filter(matches)}
                loading={org.isLoading}
                byName={byName}
                labelOf={labelOf}
                lang={lang}
                empty={
                  query
                    ? t(
                        "No connection matches your search.",
                        "Keine Verbindung passt zu deiner Suche.",
                      )
                    : t(
                        "No organisation connection yet. Add one with “New connection”.",
                        "Noch keine Verbindung der Organisation. Lege eine mit „Neue Verbindung“ an.",
                      )
                }
                onEdit={(c) =>
                  open(c.integration as string, "organisation", { editCredentialId: c.id })
                }
                onReconnect={(c) => open(c.integration as string, "organisation")}
                onTest={runTest}
                onDepartments={setDepartmentsOf}
                onRemove={(c) => revoke(c, null)}
                hideEmpty={plainCount > 0}
              />
              <OrganisationCredentials excludeTypes={integrationTypes} query={query} embedded />
            </Panel>
          </TabsContent>
          <TabsContent value="members" className="mt-3">
            <Panel className="px-4 py-3">
              <MemberConnections
                rows={memberRows}
                labelOf={labelOf}
                lang={lang}
                onRevoke={(c) => revoke(c, c.ownerName ?? t("This member", "Dieses Mitglied"))}
              />
            </Panel>
          </TabsContent>
        </Tabs>
      ) : (
        <section aria-label={t("My connections", "Meine Verbindungen")} className="space-y-3">
          <div className="flex justify-end">{toolbar}</div>
          <OwnSources connections={mine.data} onReconnect={reconnectOwn} />
          <Panel className="px-4 py-1">{mineList}</Panel>
        </section>
      )}

      <NewConnectionDialog
        open={pickerOpen}
        onOpenChange={setPickerOpen}
        owner={owner}
        available={available}
        notYetAvailable={isAdmin && mayEnable ? notYetAvailable : []}
        plainTypes={owner === "organisation" && may("secret:manage") ? plainTypes : []}
        mayInstall={mayEnable}
        onPickIntegration={(i) => {
          setPickerOpen(false);
          open(i.name, owner);
        }}
        onMakeAvailable={(i) =>
          void makeAvailable(i, () => {
            setPickerOpen(false);
            open(i.name, owner);
          })
        }
        onCustom={
          mayEnable
            ? () => {
                setPickerOpen(false);
                setCustomOpen(true);
              }
            : undefined
        }
        onPickPlainType={(type) => {
          setPickerOpen(false);
          setPlainType(type);
        }}
      />
      <CreateCredentialDialog
        open={plainType !== null}
        onOpenChange={(next) => !next && setPlainType(null)}
        types={credentialTypes.data ?? []}
        initialType={plainType ?? undefined}
      />

      {dialog && (
        <ConnectDialog
          integration={dialog.integration}
          defaultOwner={dialog.owner}
          editCredentialId={dialog.editCredentialId}
          preselect={dialog.preselect}
          open
          onOpenChange={(next) => !next && setDialog(null)}
        />
      )}
      {customOpen && <CustomMcpWizard open={customOpen} onOpenChange={setCustomOpen} />}
      <LoginDepartmentsDialog
        login={departmentsOf && { ...departmentsOf, name: departmentsOf.accountLabel }}
        onOpenChange={(next) => !next && setDepartmentsOf(null)}
      />
      {ConfirmDialog}
    </div>
  );
}

const WARN = "text-amber-600 dark:text-amber-400";

function statusText(c: Connection, t: (en: string, de: string) => string): string {
  if (c.status === "failed") return t("Test failed", "Test fehlgeschlagen");
  if (isBroken(c)) return t("Needs reconnecting", "Erneut verbinden nötig");
  if (c.status === "untested") return t("Not tested", "Nicht getestet");
  return t("Active", "Aktiv");
}

/** Which departments an organisation login is enabled for, in a few words. */
function enabledText(c: Connection, t: (en: string, de: string) => string): string {
  if (c.kind !== "credential") return "";
  if (c.allDepartments) return t("all departments", "alle Abteilungen");
  const n = c.departmentIds?.length ?? 0;
  if (n === 0) return t("no department yet", "noch keine Abteilung");
  return n === 1
    ? t("1 department", "1 Abteilung")
    : t("{count} departments", "{count} Abteilungen").replace("{count}", String(n));
}

/** A login field's label in the viewer's language, else its key. */
function fieldLabel(integration: Integration | undefined, key: string, lang: string): string {
  const field = integration?.credentialFields.find((f) => f.key === key);
  return field ? resolveTranslation(field.label, field.label_translations, lang) : key;
}

/** The stored connections of one tab, one row each: the app's icon, the
 *  login's name, the app and its state, how many agents use it, and its
 *  actions. New ones come from "New connection". */
function ConnectionList({
  rows,
  loading,
  byName,
  labelOf,
  lang,
  empty,
  hideEmpty = false,
  onEdit,
  onReconnect,
  onTest,
  onDepartments,
  onRemove,
}: {
  rows: Connection[];
  loading: boolean;
  byName: Map<string, Integration>;
  labelOf: (c: Connection) => string;
  lang: string;
  empty: string;
  /** Something else follows in the same list: no empty note. */
  hideEmpty?: boolean;
  onEdit: (c: Connection) => void;
  onReconnect: (c: Connection) => void;
  onTest: (c: Connection) => void;
  /** An organisation login: choose the departments it is enabled for. */
  onDepartments?: (c: Connection) => void;
  onRemove: (c: Connection) => void;
}) {
  const t = useT();
  if (rows.length === 0) {
    if (loading || hideEmpty) return null;
    return <p className="py-4 text-sm text-muted-foreground">{empty}</p>;
  }
  return (
    <RowList>
      {rows.map((c) => {
        const integration = c.integration ? byName.get(c.integration) : undefined;
        const broken = isBroken(c);
        const incomplete = c.incomplete ?? [];
        const agents = c.usedBy?.agents.length ?? 0;
        const organisation = c.owner === "organisation";
        return (
          <ConnectionRow
            key={c.id}
            icon={
              integration ? (
                <IntegrationIcon integration={integration} size={22} />
              ) : (
                <Plug className="size-5 text-muted-foreground" aria-hidden />
              )
            }
            title={c.accountLabel}
            warn={broken || c.status === "failed"}
            detail={[
              labelOf(c),
              broken
                ? t("Needs reconnecting", "Erneut verbinden nötig")
                : c.status === "failed"
                  ? t("Test failed", "Test fehlgeschlagen")
                  : t(
                      `since ${shortDate(c.createdAt, lang)}`,
                      `seit ${shortDate(c.createdAt, lang)}`,
                    ),
              organisation ? enabledText(c, t) : "",
            ]
              .filter(Boolean)
              .join(" · ")}
            aside={
              incomplete.length > 0 ? (
                <span className={WARN}>
                  {incompleteText(
                    t,
                    c.accountLabel,
                    incomplete.map((key) => fieldLabel(integration, key, lang)),
                  )}
                </span>
              ) : undefined
            }
            badge={<UsageBadge count={agents} label={usedByText(t, c.usedBy)} />}
          >
            {c.kind === "credential" && (
              <Button
                size="sm"
                variant="outline"
                aria-label={t(`Test ${c.accountLabel}`, `${c.accountLabel} testen`)}
                onClick={() => onTest(c)}
              >
                {t("Test", "Testen")}
              </Button>
            )}
            {c.kind === "credential" && c.integration && (
              <Button
                size="sm"
                variant="outline"
                aria-label={t(`Edit ${c.accountLabel}`, `${c.accountLabel} bearbeiten`)}
                onClick={() => onEdit(c)}
              >
                {t("Edit", "Bearbeiten")}
              </Button>
            )}
            {onDepartments && c.kind === "credential" && organisation && (
              <Button
                size="sm"
                variant="outline"
                aria-label={t(
                  `Departments of ${c.accountLabel}`,
                  `Abteilungen von ${c.accountLabel}`,
                )}
                onClick={() => onDepartments(c)}
              >
                {t("Departments", "Abteilungen")}
              </Button>
            )}
            {broken && c.integration && (
              <Button size="sm" onClick={() => onReconnect(c)}>
                {t("Reconnect", "Erneut verbinden")}
              </Button>
            )}
            <Button
              size="sm"
              variant={broken ? "ghost" : "outline"}
              aria-label={t(`Disconnect ${c.accountLabel}`, `${c.accountLabel} trennen`)}
              onClick={() => onRemove(c)}
            >
              {t("Disconnect", "Trennen")}
            </Button>
          </ConnectionRow>
        );
      })}
    </RowList>
  );
}

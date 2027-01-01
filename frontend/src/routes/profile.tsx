import { createFileRoute } from "@tanstack/react-router";
import { Check, Copy, Link2, Pencil, Trash2 } from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { NotificationSettings } from "@/components/notification-settings";
import { ApiKeysPanel } from "@/components/api-keys-panel";
import { PersonalAssistantsPanel } from "@/components/personal-assistants-panel";
import {
  AccountManagementLink,
  OrganisationIdLine,
  UserIdLine,
} from "@/components/sign-in-identity";
import { BackupCodesReveal } from "@/components/totp-backup-codes";
import { EmailEnroll, PasskeyEnroll } from "@/components/second-factor";
import { TotpEnroll } from "@/components/totp-enroll";
import { hintOnlyText } from "@/lib/channel-text";
import { allowRuleLabel } from "@/lib/always-allow";
import { useT } from "@/lib/i18n";
import { signOutLocally } from "@/lib/sign-out";
import { removePasskey, removeSecondFactor, renamePasskey, type TwoFactorMethod } from "@/lib/totp";
import { methodLabel } from "@/lib/two-factor";
import { API_URL, ApiError, api, getToken, revokeAllSessions } from "@/lib/api";
import {
  useAuth,
  useAuthConfig,
  useAvailableChannels,
  useChannelBindings,
  useEndOwnChannelLink,
  useOwnChannelLinks,
  useRequestChannelLink,
  useRevokeChannelBinding,
  useRevokeToolAllowRule,
  useToolAllowRules,
} from "@/lib/hooks";
import { useCan } from "@/lib/governance-hooks";
import { EditionProfileSections } from "@/edition/slots";
import { cn } from "@/lib/utils";
import { PushDeviceSection } from "@/components/push-device-section";

export const Route = createFileRoute("/profile")({
  component: ProfilePage,
});

/** `PUT /auth/me/password` and `PUT /auth/me/email` answer a wrong CURRENT
 *  PASSWORD with a 401 (`_verified_or_401` in `auth.py`) -- the very status
 *  `api.put`'s shared `request()` (`@/lib/api`) treats everywhere else as
 *  "the session itself expired," reacting by signing the caller out and
 *  reloading the page before the promise it returns ever rejects. Routing
 *  these two calls through `api.put` would turn a mistyped current password
 *  into an involuntary sign-out instead of a "that password is wrong"
 *  message on the form. So they go through a bare `fetch` instead, exactly
 *  the way `@/lib/totp`'s client already does for its own "don't touch the
 *  shared 401 handling" reason. */
async function putConfirmingPassword<T>(path: string, body: unknown): Promise<T> {
  const token = await getToken();
  const res = await fetch(`${API_URL}${path}`, {
    method: "PUT",
    headers: {
      "content-type": "application/json",
      authorization: `Bearer ${token}`,
    },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const error = await res.json().catch(() => ({ detail: res.statusText }));
    throw new Error(typeof error.detail === "string" ? error.detail : "Request failed");
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export function AccountPanel({ initialDisplayName }: { initialDisplayName: string }) {
  const t = useT();
  const { data: authConfig } = useAuthConfig();
  const { data: me } = useAuth();
  // An external identity provider owns sign-in email and password. When the
  // deployment names its account page, send the person there instead of
  // offering forms the backend would refuse.
  const localAuth = authConfig?.mode === "community" && authConfig?.memberInvites !== "external";
  const accountUrl = !localAuth ? authConfig?.accountManagementUrl : null;
  const signInEmail = me?.email || me?.subject || "";
  const [displayName, setDisplayName] = useState(initialDisplayName);
  // `initialDisplayName` arrives from `useAuth()` (`GET /me`), which is still
  // pending on this component's first render -- `useState`'s initializer only
  // runs once, so without this the field would stay stuck on the empty string
  // it mounted with even after the real name lands a moment later.
  useEffect(() => {
    setDisplayName(initialDisplayName);
  }, [initialDisplayName]);
  const [nameBusy, setNameBusy] = useState(false);

  const [showPasswordForm, setShowPasswordForm] = useState(false);
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [passwordBusy, setPasswordBusy] = useState(false);

  const [showEmailForm, setShowEmailForm] = useState(false);
  const [emailCurrentPassword, setEmailCurrentPassword] = useState("");
  const [newEmail, setNewEmail] = useState("");
  const [emailBusy, setEmailBusy] = useState(false);
  const [emailPendingConfirmation, setEmailPendingConfirmation] = useState<string | null>(null);

  async function saveDisplayName() {
    setNameBusy(true);
    try {
      await api.put("/auth/me/display-name", { displayName });
      toast.success(t("Name updated", "Name aktualisiert"));
    } catch (err) {
      toast.error(t("Could not update your name.", "Name konnte nicht aktualisiert werden."), {
        description: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setNameBusy(false);
    }
  }

  async function changePassword() {
    setPasswordBusy(true);
    try {
      await putConfirmingPassword("/auth/me/password", { currentPassword, newPassword });
      toast.success(t("Password changed", "Passwort geändert"));
      setShowPasswordForm(false);
      setCurrentPassword("");
      setNewPassword("");
    } catch (err) {
      toast.error(t("Could not change your password.", "Passwort konnte nicht geändert werden."), {
        description: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setPasswordBusy(false);
    }
  }

  async function changeEmail() {
    setEmailBusy(true);
    try {
      const r = await putConfirmingPassword<{
        verificationRequired: boolean;
        sentTo?: string;
        reauthRequired: boolean;
      }>("/auth/me/email", { currentPassword: emailCurrentPassword, newEmail });
      if (r.reauthRequired) {
        // Immediate-apply branch (no mail server configured): the backend has
        // just rewritten `org_member.subject`, and this session's token still
        // names the former one: every request with it is refused from now on
        // (see `EmailChangeResponse.reauth_required` in auth.py). Same
        // precedence and same steps as the sign-out button in `app-shell.tsx`.
        await signOutLocally(t);
        return;
      }
      if (r.verificationRequired) {
        setEmailPendingConfirmation(r.sentTo ?? newEmail);
      } else {
        toast.success(t("Email updated", "E-Mail aktualisiert"));
        setShowEmailForm(false);
      }
      setEmailCurrentPassword("");
      setNewEmail("");
    } catch (err) {
      toast.error(t("Could not change your email.", "E-Mail konnte nicht geändert werden."), {
        description: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setEmailBusy(false);
    }
  }

  return (
    <Panel className="p-4">
      <h2 className="mb-3 text-sm font-semibold text-foreground">{t("Account", "Konto")}</h2>

      <div className="mb-4">
        <label className="mb-1 block text-xs font-medium text-muted-foreground">
          {t("Display name", "Anzeigename")}
        </label>
        <div className="flex gap-2">
          <input
            type="text"
            value={displayName}
            onChange={(e) => setDisplayName(e.target.value)}
            className="h-8 flex-1 rounded-md border border-border bg-background/60 px-2 text-sm"
          />
          <button
            type="button"
            disabled={nameBusy || !displayName.trim()}
            onClick={saveDisplayName}
            className="h-8 shrink-0 rounded-md border border-border bg-panel px-3 text-xs font-medium text-foreground transition hover:bg-accent disabled:opacity-50"
          >
            {t("Save", "Speichern")}
          </button>
        </div>
      </div>

      {accountUrl ? (
        <div className="grid gap-2 border-t border-border pt-4">
          <div>
            <div className="mb-1 text-xs font-medium text-muted-foreground">
              {t("Sign-in email", "Anmelde-E-Mail")}
            </div>
            <div className="text-sm text-foreground">{signInEmail}</div>
          </div>
          {me?.subject && signInEmail !== me.subject && <UserIdLine subject={me.subject} />}
          <AccountManagementLink url={accountUrl} />
        </div>
      ) : (
        <>
          <div className="mb-4 border-t border-border pt-4">
            {!showPasswordForm ? (
              <button
                type="button"
                onClick={() => setShowPasswordForm(true)}
                className="h-8 rounded-md border border-border bg-panel px-3 text-xs font-medium text-foreground transition hover:bg-accent"
              >
                {t("Change password", "Passwort ändern")}
              </button>
            ) : (
              <div className="space-y-2">
                <input
                  type="password"
                  placeholder={t("Current password", "Aktuelles Passwort")}
                  value={currentPassword}
                  onChange={(e) => setCurrentPassword(e.target.value)}
                  className="h-8 w-full rounded-md border border-border bg-background/60 px-2 text-sm"
                />
                <input
                  type="password"
                  placeholder={t("New password", "Neues Passwort")}
                  value={newPassword}
                  onChange={(e) => setNewPassword(e.target.value)}
                  className="h-8 w-full rounded-md border border-border bg-background/60 px-2 text-sm"
                />
                <div className="flex gap-2">
                  <button
                    type="button"
                    disabled={passwordBusy || !currentPassword || newPassword.length < 8}
                    onClick={changePassword}
                    className="h-8 rounded-md border border-border bg-panel px-3 text-xs font-medium text-foreground transition hover:bg-accent disabled:opacity-50"
                  >
                    {t("Save", "Speichern")}
                  </button>
                  <button
                    type="button"
                    onClick={() => setShowPasswordForm(false)}
                    className="h-8 rounded-md border border-border px-3 text-xs text-muted-foreground transition hover:text-foreground"
                  >
                    {t("Cancel", "Abbrechen")}
                  </button>
                </div>
              </div>
            )}
          </div>

          <div className="border-t border-border pt-4">
            {emailPendingConfirmation ? (
              <p className="text-xs text-muted-foreground">
                {t(
                  `Check your inbox at ${emailPendingConfirmation} to confirm this change.`,
                  `Bestätige die Änderung über den Link, den wir an ${emailPendingConfirmation} geschickt haben.`,
                )}
              </p>
            ) : !showEmailForm ? (
              <button
                type="button"
                onClick={() => setShowEmailForm(true)}
                className="h-8 rounded-md border border-border bg-panel px-3 text-xs font-medium text-foreground transition hover:bg-accent"
              >
                {t("Change email", "E-Mail ändern")}
              </button>
            ) : (
              <div className="space-y-2">
                <input
                  type="password"
                  placeholder={t("Current password", "Aktuelles Passwort")}
                  value={emailCurrentPassword}
                  onChange={(e) => setEmailCurrentPassword(e.target.value)}
                  className="h-8 w-full rounded-md border border-border bg-background/60 px-2 text-sm"
                />
                <input
                  type="email"
                  placeholder={t("New email", "Neue E-Mail")}
                  value={newEmail}
                  onChange={(e) => setNewEmail(e.target.value)}
                  className="h-8 w-full rounded-md border border-border bg-background/60 px-2 text-sm"
                />
                <p className="text-xs text-muted-foreground">
                  {t(
                    "From then on you sign in with the new email. You may be signed out here first.",
                    "Danach meldest du dich mit der neuen E-Mail an. Hier wirst du dafür vielleicht abgemeldet.",
                  )}
                </p>
                <div className="flex gap-2">
                  <button
                    type="button"
                    disabled={emailBusy || !emailCurrentPassword || !newEmail}
                    onClick={changeEmail}
                    className="h-8 rounded-md border border-border bg-panel px-3 text-xs font-medium text-foreground transition hover:bg-accent disabled:opacity-50"
                  >
                    {t("Save", "Speichern")}
                  </button>
                  <button
                    type="button"
                    onClick={() => setShowEmailForm(false)}
                    className="h-8 rounded-md border border-border px-3 text-xs text-muted-foreground transition hover:text-foreground"
                  >
                    {t("Cancel", "Abbrechen")}
                  </button>
                </div>
              </div>
            )}
          </div>
        </>
      )}

      {me?.tenantId && (
        <div className="mt-4 border-t border-border pt-4">
          <OrganisationIdLine tenantId={me.tenantId} />
        </div>
      )}
    </Panel>
  );
}

export function ProfilePage() {
  const t = useT();
  const { data: currentUser } = useAuth();
  return (
    <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
      <AccountPanel initialDisplayName={currentUser?.displayName ?? ""} />
      <Panel className="p-4">
        <h2 className="mb-3 text-sm font-semibold text-foreground">
          {t("Notifications", "Benachrichtigungen")}
        </h2>
        <PushDeviceSection />
        <div className="mt-4 border-t border-border pt-4">
          <h3 className="mb-2 text-sm font-medium text-foreground">
            {t(
              "What do you want to be notified about?",
              "Worüber willst du benachrichtigt werden?",
            )}
          </h3>
          <NotificationSettings />
        </div>
      </Panel>
      <TwoFactorPanel />
      <SignOutEverywherePanel />
      <ApiKeysPanel />
      <PersonalAssistantsPanel />
      <ApprovalChannelsPanel />
      <ToolAllowRulesPanel />
      <EditionProfileSections />
    </div>
  );
}

/** "Sign out on all devices": ends every remembered session of the caller,
 *  then this one. Only where the instance keeps sessions itself; an identity
 *  provider that does (Keycloak) answers 404 and the panel goes away. */
function SignOutEverywherePanel() {
  const t = useT();
  const { data: authConfig } = useAuthConfig();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  if (
    authConfig?.mode !== "community" ||
    authConfig.memberInvites === "external" ||
    authConfig.rememberSessions !== true ||
    unavailable
  ) {
    return null;
  }

  async function signOutEverywhere() {
    setBusy(true);
    try {
      await revokeAllSessions();
    } catch (err) {
      setBusy(false);
      if (err instanceof ApiError && err.status === 404) {
        setUnavailable(true);
        return;
      }
      toast.error(
        t(
          "Could not sign you out on all devices.",
          "Abmelden auf allen Geräten hat nicht geklappt.",
        ),
        { description: err instanceof Error ? err.message : String(err) },
      );
      return;
    }
    await signOutLocally(t);
  }

  return (
    <Panel className="p-4">
      <h2 className="mb-1 text-sm font-semibold text-foreground">
        {t("Signed-in devices", "Angemeldete Geräte")}
      </h2>
      <p className="mb-3 text-xs text-muted-foreground">
        {t(
          "Devices you stay signed in on remember you. Signing out on all devices ends this one now and every other one within an hour at most.",
          "Geräte, auf denen du angemeldet bleibst, erkennen dich wieder. Wenn du dich auf allen Geräten abmeldest, endet dieses sofort und jedes andere spätestens nach einer Stunde.",
        )}
      </p>
      <button
        type="button"
        disabled={busy}
        onClick={() => setConfirming(true)}
        className="h-8 rounded-md border border-destructive/40 px-3 text-xs font-medium text-destructive transition hover:bg-destructive/10 disabled:opacity-50"
      >
        {t("Sign out on all devices", "Auf allen Geräten abmelden")}
      </button>
      <AlertDialog open={confirming} onOpenChange={setConfirming}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {t("Sign out on all devices?", "Auf allen Geräten abmelden?")}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {t(
                "You will be signed out here now. Every other device is signed out within an hour at most, and has to sign in again.",
                "Du wirst hier sofort abgemeldet. Jedes andere Gerät wird spätestens nach einer Stunde abgemeldet und muss sich neu anmelden.",
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("Cancel", "Abbrechen")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                setConfirming(false);
                void signOutEverywhere();
              }}
            >
              {t("Sign out everywhere", "Überall abmelden")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </Panel>
  );
}

interface PasskeyDTO {
  id: string;
  label: string;
  createdAt: string;
  lastUsedAt: string | null;
  removable: boolean;
}

interface SecondFactorsDTO {
  methods: { method: string; label: string; allowed: boolean; removable: boolean }[];
  passkeys: PasskeyDTO[];
  allowedMethods: string[];
  enrollableMethods: string[];
  required: boolean;
  backupCodesLeft: number;
}

/** Asks for the current password before a removal. */
function RemovePrompt({
  busy,
  onRemove,
  onCancel,
}: {
  busy: boolean;
  onRemove: (password: string) => void;
  onCancel: () => void;
}) {
  const t = useT();
  const [password, setPassword] = useState("");
  return (
    <div className="mt-2 space-y-2">
      <input
        type="password"
        placeholder={t("Current password", "Aktuelles Passwort")}
        value={password}
        onChange={(e) => setPassword(e.target.value)}
        className="h-8 w-full rounded-md border border-border bg-background/60 px-2 text-sm"
      />
      <div className="flex gap-2">
        <button
          type="button"
          disabled={busy || !password}
          onClick={() => onRemove(password)}
          className="h-8 rounded-md border border-destructive/40 px-3 text-xs font-medium text-destructive transition hover:bg-destructive/10 disabled:opacity-50"
        >
          {t("Remove", "Entfernen")}
        </button>
        <button
          type="button"
          onClick={onCancel}
          className="h-8 rounded-md border border-border px-3 text-xs text-muted-foreground transition hover:text-foreground"
        >
          {t("Cancel", "Abbrechen")}
        </button>
      </div>
    </div>
  );
}

/** The caller's own second factors: add one the policy allows (a passkey
 *  as often as they like), remove one (password-checked; the server refuses
 *  the last one the policy requires), rename a passkey, and regenerate
 *  backup codes. */
export function TwoFactorPanel() {
  const t = useT();
  const [data, setData] = useState<SecondFactorsDTO | null>(null);
  const [busy, setBusy] = useState(false);
  const [adding, setAdding] = useState<{ method: TwoFactorMethod; token: string } | null>(null);
  // A method name, or `passkey:<id>` for one passkey.
  const [removing, setRemoving] = useState<string | null>(null);
  const [renaming, setRenaming] = useState<{ id: string; label: string } | null>(null);
  const [regeneratedCodes, setRegeneratedCodes] = useState<string[] | null>(null);

  const load = () =>
    api
      .get<SecondFactorsDTO>("/auth/two-factor/methods")
      .then(setData)
      .catch(() => setData(null));

  useEffect(() => {
    load();
  }, []);

  const methods = data?.methods ?? [];
  const enrolled = new Set(methods.map((m) => m.method));
  const passkeys = data?.passkeys ?? [];
  // A member can hold several passkeys, but one of each other method.
  const addable = (data?.enrollableMethods ?? []).filter(
    (m): m is TwoFactorMethod =>
      m === "passkey" || ((m === "totp" || m === "email") && !enrolled.has(m)),
  );

  async function startAdding(method: TwoFactorMethod) {
    // The enrolment components take a bearer token: the member's own session
    // here, resolved before mounting them.
    setBusy(true);
    try {
      setAdding({ method, token: await getToken() });
    } catch {
      toast.error(t("Could not start enrollment.", "Einrichtung konnte nicht gestartet werden."));
    } finally {
      setBusy(false);
    }
  }

  async function remove(method: string, password: string) {
    setBusy(true);
    try {
      await removeSecondFactor(await getToken(), method, password);
      toast.success(t(`${methodLabel(method, t)} removed`, `${methodLabel(method, t)} entfernt`));
      setRemoving(null);
      await load();
    } catch (err) {
      toast.error(t("Could not remove the method.", "Methode konnte nicht entfernt werden."), {
        description: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setBusy(false);
    }
  }

  async function removeOnePasskey(passkey: PasskeyDTO, password: string) {
    setBusy(true);
    try {
      await removePasskey(await getToken(), passkey.id, password);
      toast.success(t(`${passkey.label} removed`, `${passkey.label} entfernt`));
      setRemoving(null);
      await load();
    } catch (err) {
      toast.error(t("Could not remove the passkey.", "Passkey konnte nicht entfernt werden."), {
        description: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setBusy(false);
    }
  }

  async function rename() {
    if (!renaming) return;
    setBusy(true);
    try {
      await renamePasskey(await getToken(), renaming.id, renaming.label.trim());
      setRenaming(null);
      await load();
    } catch (err) {
      toast.error(t("Could not rename the passkey.", "Passkey konnte nicht umbenannt werden."), {
        description: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setBusy(false);
    }
  }

  async function regenerate() {
    setBusy(true);
    try {
      const r = await api.post<{ backupCodes: string[] }>("/auth/totp/regenerate-backup-codes");
      setRegeneratedCodes(r.backupCodes);
    } catch {
      toast.error(
        t("Could not regenerate backup codes.", "Backup-Codes konnten nicht neu erzeugt werden."),
      );
    } finally {
      setBusy(false);
    }
  }

  const done = () => {
    setAdding(null);
    toast.success(
      t("Two-factor authentication enabled", "Zwei-Faktor-Authentifizierung aktiviert"),
    );
    void load();
  };

  const requiredHint = t(
    "Your organisation requires a second factor. Add another method first.",
    "Deine Organisation verlangt einen zweiten Faktor. Füge zuerst eine andere Methode hinzu.",
  );

  let body;
  if (adding) {
    body =
      adding.method === "totp" ? (
        <TotpEnroll token={adding.token} onDone={done} />
      ) : adding.method === "passkey" ? (
        <PasskeyEnroll token={adding.token} onDone={done} />
      ) : (
        <EmailEnroll token={adding.token} onDone={done} />
      );
  } else if (regeneratedCodes) {
    body = (
      <BackupCodesReveal
        codes={regeneratedCodes}
        onAcknowledge={() => {
          setRegeneratedCodes(null);
          void load();
        }}
      />
    );
  } else {
    body = (
      <div className="space-y-3">
        <div className="text-sm font-medium text-foreground">
          {methods.length > 0 ? t("Enabled", "Aktiviert") : t("Not enabled", "Nicht aktiviert")}
          {data?.required && (
            <span className="ml-2 text-xs font-normal text-muted-foreground">
              {t("Required by your organisation", "Von deiner Organisation verlangt")}
            </span>
          )}
        </div>
        {methods.length > 0 && (
          <ul className="space-y-1.5">
            {methods.map((m) => {
              const name = methodLabel(m.method, t);
              return (
                <li
                  key={m.method}
                  className="rounded-md border border-border bg-background/30 px-2.5 py-1.5 text-xs"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="min-w-0">
                      <span className="font-medium text-foreground">{name}</span>
                      {m.label && (
                        <span className="ml-1.5 truncate text-muted-foreground">{m.label}</span>
                      )}
                      {!m.allowed && (
                        <span className="ml-1.5 text-muted-foreground">
                          {t(
                            "(no longer allowed by your organisation)",
                            "(von deiner Organisation nicht mehr erlaubt)",
                          )}
                        </span>
                      )}
                    </span>
                    {m.method !== "passkey" && (
                      <button
                        type="button"
                        disabled={busy || !m.removable}
                        aria-label={t(`Remove ${name}`, `${name} entfernen`)}
                        title={m.removable ? undefined : requiredHint}
                        onClick={() => setRemoving(m.method)}
                        className="grid h-6 w-6 shrink-0 place-items-center rounded-md text-muted-foreground transition hover:text-destructive disabled:opacity-40"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>
                  {removing === m.method && (
                    <RemovePrompt
                      busy={busy}
                      onRemove={(password) => remove(m.method, password)}
                      onCancel={() => setRemoving(null)}
                    />
                  )}
                  {m.method === "passkey" && passkeys.length > 0 && (
                    <ul className="mt-1.5 space-y-1 border-l border-border pl-2.5">
                      {passkeys.map((p) => (
                        <li key={p.id}>
                          <div className="flex items-center justify-between gap-2">
                            {renaming?.id === p.id ? (
                              <span className="flex min-w-0 flex-1 gap-1.5">
                                <input
                                  aria-label={t(
                                    `New name for ${p.label}`,
                                    `Neuer Name für ${p.label}`,
                                  )}
                                  value={renaming.label}
                                  maxLength={64}
                                  onChange={(e) => setRenaming({ id: p.id, label: e.target.value })}
                                  className="h-7 min-w-0 flex-1 rounded-md border border-border bg-background/60 px-2 text-xs"
                                />
                                <button
                                  type="button"
                                  disabled={busy || renaming.label.trim() === ""}
                                  onClick={rename}
                                  className="h-7 rounded-md border border-border px-2 text-xs font-medium text-foreground transition hover:bg-accent disabled:opacity-50"
                                >
                                  {t("Save", "Speichern")}
                                </button>
                                <button
                                  type="button"
                                  onClick={() => setRenaming(null)}
                                  className="h-7 rounded-md px-2 text-xs text-muted-foreground transition hover:text-foreground"
                                >
                                  {t("Cancel", "Abbrechen")}
                                </button>
                              </span>
                            ) : (
                              <span className="min-w-0 truncate">
                                <span className="text-foreground">{p.label}</span>
                                <span className="ml-1.5 text-muted-foreground">
                                  {p.lastUsedAt
                                    ? t(
                                        `last used ${new Date(p.lastUsedAt).toLocaleDateString()}`,
                                        `zuletzt verwendet am ${new Date(p.lastUsedAt).toLocaleDateString()}`,
                                      )
                                    : t("not used yet", "noch nicht verwendet")}
                                </span>
                              </span>
                            )}
                            {renaming?.id !== p.id && (
                              <span className="flex shrink-0 gap-0.5">
                                <button
                                  type="button"
                                  disabled={busy}
                                  aria-label={t(`Rename ${p.label}`, `${p.label} umbenennen`)}
                                  onClick={() => setRenaming({ id: p.id, label: p.label })}
                                  className="grid h-6 w-6 place-items-center rounded-md text-muted-foreground transition hover:text-foreground disabled:opacity-40"
                                >
                                  <Pencil className="h-3.5 w-3.5" />
                                </button>
                                <button
                                  type="button"
                                  disabled={busy || !p.removable}
                                  aria-label={t(`Remove ${p.label}`, `${p.label} entfernen`)}
                                  title={p.removable ? undefined : requiredHint}
                                  onClick={() => setRemoving(`passkey:${p.id}`)}
                                  className="grid h-6 w-6 place-items-center rounded-md text-muted-foreground transition hover:text-destructive disabled:opacity-40"
                                >
                                  <Trash2 className="h-3.5 w-3.5" />
                                </button>
                              </span>
                            )}
                          </div>
                          {removing === `passkey:${p.id}` && (
                            <RemovePrompt
                              busy={busy}
                              onRemove={(password) => removeOnePasskey(p, password)}
                              onCancel={() => setRemoving(null)}
                            />
                          )}
                        </li>
                      ))}
                    </ul>
                  )}
                </li>
              );
            })}
          </ul>
        )}
        {addable.length > 0 && (
          <div className="flex flex-wrap gap-2">
            {addable.map((m) => (
              <button
                key={m}
                type="button"
                disabled={data === null || busy}
                onClick={() => startAdding(m)}
                className="h-8 rounded-md border border-border bg-panel px-3 text-xs font-medium text-foreground transition hover:bg-accent disabled:opacity-50"
              >
                {t(`Add ${methodLabel(m, t).toLowerCase()}`, `${methodLabel(m, t)} hinzufügen`)}
              </button>
            ))}
          </div>
        )}
        {methods.length > 0 && (
          <div className="flex items-center justify-between gap-3 border-t border-border pt-3">
            <div className="text-xs text-muted-foreground">
              {t(
                `${data?.backupCodesLeft ?? 0} backup codes left`,
                `${data?.backupCodesLeft ?? 0} Backup-Codes übrig`,
              )}
            </div>
            <button
              type="button"
              disabled={busy}
              onClick={regenerate}
              className="h-8 shrink-0 rounded-md border border-border bg-panel px-3 text-xs font-medium text-foreground transition hover:bg-accent disabled:opacity-50"
            >
              {t("Regenerate backup codes", "Backup-Codes neu erzeugen")}
            </button>
          </div>
        )}
      </div>
    );
  }

  return (
    <Panel className="p-4">
      <h2 className="mb-3 text-sm font-semibold text-foreground">
        {t("Two-factor authentication", "Zwei-Faktor-Authentifizierung")}
      </h2>
      {body}
    </Panel>
  );
}

/** One linked account, in the caller's own list and in the organisation's. */
function ChannelLinkRow({
  label,
  notes,
  needsRelink,
  onEnd,
  ending,
}: {
  label: string;
  notes?: string[];
  needsRelink?: boolean;
  /** Absent: the caller may only look. */
  onEnd?: () => void;
  ending: boolean;
}) {
  const t = useT();
  const said = needsRelink
    ? [
        t(
          "Not known to be a direct chat, so nothing is sent there any more. Link it again in a direct chat with the bot.",
          "Nicht als Direktchat erkennbar, deshalb wird dorthin nichts mehr gesendet. Verknüpfe es im Direktchat mit dem Bot neu.",
        ),
      ]
    : (notes ?? []);
  return (
    <li className="flex items-center justify-between gap-2 rounded-md border border-border bg-background/30 px-2.5 py-1.5 text-xs">
      <div className="min-w-0">
        <span className="font-medium text-foreground">{label}</span>
        {said.map((note) => (
          <p key={note} className="mt-0.5 text-muted-foreground">
            {note}
          </p>
        ))}
      </div>
      {onEnd && (
        <button
          type="button"
          onClick={onEnd}
          disabled={ending}
          aria-label={t(`Remove the link with ${label}`, `Verknüpfung mit ${label} entfernen`)}
          className="grid h-6 w-6 shrink-0 place-items-center rounded-md text-muted-foreground transition hover:text-destructive disabled:opacity-50"
        >
          <Trash2 className="h-3.5 w-3.5" />
        </button>
      )}
    </li>
  );
}

/** Personal channel linking (§5.6) -- distinct from a capa's own admin setup
 * (bot token, done once via CapaSetupDialog): the step a PERSON takes to link
 * their own chat, so that Oscar answers and approvals reach them there. The
 * organisation's list below it is for who has to audit who can decide from a phone. */
function ApprovalChannelsPanel() {
  const t = useT();
  const can = useCan();
  const canLink = can("copilot:use");
  const canView = can("channel:view");
  const canManage = can("channel:manage");
  const { data: channels = [] } = useAvailableChannels(canLink);
  const { data: own = [] } = useOwnChannelLinks();
  const { data: bindings = [] } = useChannelBindings(canView);
  const requestLink = useRequestChannelLink();
  const endOwn = useEndOwnChannelLink();
  const revokeBinding = useRevokeChannelBinding();
  const [issued, setIssued] = useState<{ channel: string; code: string; expiresAt: string } | null>(
    null,
  );
  const [copied, setCopied] = useState(false);

  // Whoever has a link may see and end it, also when they may no longer make one.
  const showOwn = canLink || own.length > 0;
  if (!showOwn && !canView) return null;

  const issuedFor = channels.find((c) => c.id === issued?.channel)?.label ?? issued?.channel;
  const toasts = {
    onSuccess: () => toast.success(t("Link removed", "Verknüpfung entfernt")),
    onError: () =>
      toast.error(t("Couldn't remove the link", "Verknüpfung konnte nicht entfernt werden")),
  };

  function request(channel: string) {
    setIssued(null);
    requestLink.mutate(channel, {
      onSuccess: (r) => {
        setIssued(r);
        setCopied(false);
      },
      onError: (err) =>
        toast.error(t("Couldn't create a link code", "Link-Code konnte nicht erstellt werden"), {
          description: err instanceof Error ? err.message : String(err),
        }),
    });
  }

  async function copyCode() {
    if (!issued) return;
    await navigator.clipboard.writeText(issued.code);
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  }

  function notesFor(link: { channel: string; receives: boolean }): string[] {
    const notes: string[] = [];
    if (link.receives) {
      notes.push(
        t(
          "Your notices and approvals arrive here.",
          "Hier kommen deine Benachrichtigungen und Freigaben an.",
        ),
      );
    }
    if (channels.find((c) => c.id === link.channel)?.carriesContent === false) {
      notes.push(hintOnlyText(t));
    }
    return notes;
  }

  return (
    <Panel className="p-4 md:col-span-2">
      <h2 className="mb-3 text-sm font-semibold text-foreground">
        {t("Approval channels", "Freigabe-Kanäle")}
      </h2>

      {canLink && (
        <>
          <p className="mb-3 text-xs text-muted-foreground">
            {t(
              "Link your own messenger account to write to Oscar there and to get your approvals.",
              "Verknüpfe dein eigenes Messenger-Konto, um Oscar dort zu schreiben und deine Freigaben zu bekommen.",
            )}
          </p>
          <div className="mb-4 flex flex-wrap items-center gap-2">
            {channels.length === 0 && (
              <p className="text-xs text-muted-foreground">
                {t(
                  "No approval-channel capa is installed and enabled yet.",
                  "Noch keine Freigabe-Kanal-Capa installiert und aktiviert.",
                )}
              </p>
            )}
            {channels.map((c) => (
              <button
                key={c.id}
                type="button"
                disabled={requestLink.isPending}
                onClick={() => request(c.id)}
                className="inline-flex items-center gap-1.5 rounded-md border border-border bg-panel px-3 py-1.5 text-xs font-medium text-foreground transition hover:bg-accent disabled:opacity-50"
              >
                <Link2 className="h-3.5 w-3.5" />
                {t(`Link ${c.label}`, `${c.label} verknüpfen`)}
              </button>
            ))}
          </div>
        </>
      )}

      {issued && (
        <div className="mb-4 rounded-md border border-primary/40 bg-primary/5 p-3 text-xs">
          <p className="mb-2 text-foreground/90">
            {t(
              `Send this code to the ${issuedFor} bot in a direct chat, not in a group (e.g. /start <code>), before it expires.`,
              `Sende diesen Code dem ${issuedFor}-Bot im Direktchat, nicht in einer Gruppe (z. B. /start <code>), bevor er abläuft.`,
            )}
          </p>
          <div className="flex items-center gap-2">
            <code className="flex-1 rounded border border-border bg-background/60 px-2 py-1 font-mono text-sm">
              {issued.code}
            </code>
            <button
              type="button"
              onClick={copyCode}
              className="inline-flex items-center gap-1 rounded-md border border-border bg-panel px-2 py-1 text-[11px] text-muted-foreground transition hover:text-foreground"
            >
              {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}
              {copied ? t("Copied", "Kopiert") : t("Copy", "Kopieren")}
            </button>
          </div>
          <p className="mt-1.5 text-[11px] text-muted-foreground">
            {t("Expires", "Läuft ab")}: {new Date(issued.expiresAt).toLocaleString()}
          </p>
        </div>
      )}

      {showOwn && (
        <div>
          <div className="mb-1.5 text-[10px] uppercase tracking-widest text-muted-foreground">
            {t("Your accounts", "Deine Konten")}
          </div>
          {own.length === 0 ? (
            <p className="text-xs text-muted-foreground">
              {t("You have not linked an account yet.", "Du hast noch kein Konto verknüpft.")}
            </p>
          ) : (
            <ul className="space-y-1.5" aria-label={t("Your accounts", "Deine Konten")}>
              {own.map((link) => (
                <ChannelLinkRow
                  key={link.id}
                  label={link.label}
                  needsRelink={link.needsRelink}
                  notes={notesFor(link)}
                  onEnd={() => endOwn.mutate(link.id, toasts)}
                  ending={endOwn.isPending}
                />
              ))}
            </ul>
          )}
        </div>
      )}

      {canView && (
        <div className="mt-4">
          <div className="mb-1.5 text-[10px] uppercase tracking-widest text-muted-foreground">
            {t("Linked in the whole organisation", "Verknüpft in der ganzen Organisation")}
          </div>
          {bindings.length === 0 ? (
            <p className="text-xs text-muted-foreground">
              {t("No channel is linked yet.", "Noch kein Kanal verknüpft.")}
            </p>
          ) : (
            <ul
              className="space-y-1.5"
              aria-label={t(
                "Linked in the whole organisation",
                "Verknüpft in der ganzen Organisation",
              )}
            >
              {bindings.map((b) => (
                <ChannelLinkRow
                  key={b.id}
                  label={b.label}
                  needsRelink={b.needsRelink}
                  onEnd={canManage ? () => revokeBinding.mutate(b.id, toasts) : undefined}
                  ending={revokeBinding.isPending}
                />
              ))}
            </ul>
          )}
        </div>
      )}
    </Panel>
  );
}

/** The person's own "always allow for me" rules: made on an approval card,
 * revoked here. Only theirs -- the list is never anybody else's. Hidden until
 * there is one. */
function ToolAllowRulesPanel() {
  const t = useT();
  const { data } = useToolAllowRules();
  const revoke = useRevokeToolAllowRule();
  const rules = Array.isArray(data) ? data : [];
  if (rules.length === 0) return null;

  return (
    <Panel className="p-4 md:col-span-2">
      <h2 className="mb-3 text-sm font-semibold text-foreground">
        {t("Always-allowed tools", "Immer erlaubte Werkzeuge")}
      </h2>
      <ul className="space-y-1.5">
        {rules.map((rule) => (
          <li
            key={rule.id}
            className="flex items-center justify-between gap-2 rounded-md border border-border bg-background/30 px-2.5 py-1.5 text-xs"
          >
            <span className="min-w-0 truncate">
              <span className="font-medium text-foreground">{allowRuleLabel(rule, t)}</span>
              <span className="text-muted-foreground">
                {" · "}
                {rule.agentName}
                {rule.connectionName ? ` · ${rule.connectionName}` : ""}
              </span>
            </span>
            <button
              type="button"
              disabled={revoke.isPending}
              onClick={() =>
                revoke.mutate(rule.id, {
                  onError: () =>
                    toast.error(t("Couldn't revoke", "Konnte nicht widerrufen werden")),
                })
              }
              className="h-7 shrink-0 rounded-md border border-border bg-panel px-2.5 text-xs font-medium text-foreground transition hover:bg-accent disabled:opacity-50"
            >
              {t("Revoke", "Widerrufen")}
            </button>
          </li>
        ))}
      </ul>
    </Panel>
  );
}

import { createFileRoute } from "@tanstack/react-router";
import {
  CheckCircle2,
  Circle,
  Loader2,
  Mail,
  Play,
  RefreshCw,
  Save,
  Settings2,
  ShieldCheck,
  X,
} from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { BackupPanel } from "@/components/backup-panel";
import { CopilotAdminSettings } from "@/components/copilot-admin-settings";
import { CredentialPicker } from "@/components/credential-picker";
import { PersonalDepartmentsAdminPanel } from "@/components/personal-departments-admin";
import { CopilotSkillsSetting } from "@/components/settings/copilot-skills-setting";
import { PreviewScriptsSetting } from "@/components/settings/preview-scripts-setting";
import { SpeechSetting } from "@/components/settings/speech-setting";
import { WebSearchSetting } from "@/components/settings/web-search-setting";
import { LearningSetting } from "@/components/settings/learning-setting";
import { OnboardingWizard } from "@/components/onboarding/onboarding-wizard";
import { TimezoneSelect } from "@/components/timezone-select";
import { EditionSettingsSections } from "@/edition/slots";
import { useMay } from "@/lib/governance-hooks";
import { useT } from "@/lib/i18n";
import { methodLabel } from "@/lib/two-factor";
import { cn } from "@/lib/utils";
import {
  useCopilotSettings,
  useCredentials,
  useMcpConnections,
  useModels,
  useOrganizationSettings,
  useTestCredential,
  useTwoFactorSettings,
  useUpdateCopilotSettings,
  useUpdateOrganizationSettings,
  useUpdateTwoFactorSettings,
  type CredentialDTO,
  type TwoFactorPolicyDTO,
} from "@/lib/hooks";

export const Route = createFileRoute("/settings")({
  component: SettingsPage,
});

function SettingsPage() {
  const t = useT();
  const [setupOpen, setSetupOpen] = useState(false);
  return (
    <>
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <PilotSetup onOpenWizard={() => setSetupOpen(true)} />
        <OrganizationPanel />
        <MailServerSetting />
        <TwoFactorPolicyPanel />
        <CopilotSettingsPanel />
        <PreviewScriptsSetting />
        <WebSearchSetting />
        <LearningSetting />
        <SpeechSetting />
        <PersonalDepartmentsAdminPanel />
        <BackupPanel />
        <EditionSettingsSections />
      </div>
      {setupOpen && (
        // The SAME wizard as the first-run /welcome route -- there used to be
        // a second, older InstanceSetupWizard here with its own hardcoded
        // provider/model list and no real credential flow, so "Guided setup"
        // could not actually connect a provider (fixed by sharing this
        // component instead of maintaining two).
        <div
          className="fixed inset-0 z-50 grid place-items-center bg-black/60 p-4"
          onClick={() => setSetupOpen(false)}
        >
          <div
            className="w-full max-w-lg rounded-xl border border-border bg-panel p-5 shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="mb-4 flex items-center justify-between">
              <h2 className="font-serif text-lg">{t("Guided setup", "Geführte Einrichtung")}</h2>
              <button
                type="button"
                onClick={() => setSetupOpen(false)}
                className="rounded-md p-1 text-muted-foreground hover:text-foreground"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <OnboardingWizard />
          </div>
        </div>
      )}
    </>
  );
}

/** A checklist over live resources, not a separate state machine. A step is
 * complete only when the underlying API confirms it, so refreshing the page
 * can never turn pilot readiness back into a decorative progress indicator. */
function PilotSetup({ onOpenWizard }: { onOpenWizard: () => void }) {
  const t = useT();
  const { data: organization } = useOrganizationSettings();
  const { data: models = [] } = useModels();
  const { data: connections = [] } = useMcpConnections();
  const { data: credentials = [] } = useCredentials();
  const hasTestedConnection = connections.some((connection) => connection.connected);
  const hasProviderCredential = credentials.some((c) => c.credentialType.endsWith("_api_key"));
  const steps = [
    {
      label: t("Name your workspace", "Arbeitsbereich benennen"),
      done: Boolean(organization?.name.trim()),
      href: "#organization",
    },
    {
      label: t("Add a model configuration", "Modellkonfiguration anlegen"),
      done: models.length > 0,
      href: "/models",
    },
    {
      label: t("Store a provider credential", "Provider-Zugangsdaten hinterlegen"),
      done: hasProviderCredential,
      href: "/connections",
    },
    {
      label: t("Test an MCP connection", "Eine MCP-Verbindung testen"),
      done: hasTestedConnection,
      href: "/capas",
    },
  ];
  const completed = steps.filter((step) => step.done).length;

  return (
    <Panel className="p-5 md:col-span-2">
      <header className="flex items-start gap-3">
        <div className="grid h-9 w-9 place-items-center rounded-md bg-primary/15 text-primary">
          <Settings2 className="h-4 w-4" />
        </div>
        <div>
          <h3 className="font-serif text-lg">{t("Pilot setup", "Pilot-Einrichtung")}</h3>
          <p className="mt-0.5 text-xs text-muted-foreground">
            {t(
              "Complete these live checks before inviting pilot users.",
              "Erledige diese Live-Prüfungen, bevor du Pilotnutzer einlädst.",
            )}
          </p>
        </div>
        <div className="ml-auto flex items-center gap-2">
          <span className="rounded-full border border-border px-2 py-0.5 text-xs text-muted-foreground">
            {completed}/{steps.length}
          </span>
          <button
            type="button"
            onClick={onOpenWizard}
            className="inline-flex items-center gap-1 rounded-md border border-border bg-background/30 px-2 py-1 text-xs text-foreground hover:border-primary/50"
          >
            <Play className="h-3 w-3" /> {t("Guided setup", "Geführte Einrichtung")}
          </button>
        </div>
      </header>
      <ol className="mt-4 grid gap-2 md:grid-cols-2">
        {steps.map((step) => (
          <li key={step.label}>
            <a
              href={step.href}
              className="flex items-center gap-2 rounded-md border border-border bg-background/30 px-3 py-2 text-sm transition hover:border-primary/40"
            >
              {step.done ? (
                <CheckCircle2 className="h-4 w-4 shrink-0 text-[color:var(--status-running)]" />
              ) : (
                <Circle className="h-4 w-4 shrink-0 text-muted-foreground" />
              )}
              {step.label}
            </a>
          </li>
        ))}
      </ol>
      <p className="mt-3 text-[11px] text-muted-foreground">
        {t(
          "The guided setup configures the tenant you are signed into. New tenants are deliberately provisioned by the administrator CLI so the application role never receives cross-tenant write authority.",
          "Die geführte Einrichtung konfiguriert den angemeldeten Mandanten. Neue Mandanten werden bewusst über die Administrator-CLI provisioniert, damit die App-Rolle nie mandantenübergreifende Schreibrechte erhält.",
        )}
      </p>
    </Panel>
  );
}

export function OrganizationPanel() {
  const t = useT();
  const { data: organization, isLoading, error } = useOrganizationSettings();
  const update = useUpdateOrganizationSettings();
  const [name, setName] = useState("");
  const [region, setRegion] = useState("");
  const [timezone, setTimezone] = useState("UTC");

  useEffect(() => {
    if (organization) {
      setName(organization.name);
      setRegion(organization.region);
      setTimezone(organization.timezone || "UTC");
    }
  }, [organization]);

  const save = async () => {
    try {
      await update.mutateAsync({ name: name.trim(), region: region.trim(), timezone });
      toast.success(t("Organization updated", "Organisation aktualisiert"));
    } catch (err) {
      toast.error(
        err instanceof Error
          ? err.message
          : t("Could not save settings.", "Speichern fehlgeschlagen."),
      );
    }
  };

  return (
    <Panel id="organization" className="p-5">
      <h3 className="font-serif text-lg">{t("Organization", "Organisation")}</h3>
      <p className="mt-1 text-xs text-muted-foreground">
        {t("Basic details of your workspace.", "Grunddaten deines Arbeitsbereichs.")}
      </p>
      {isLoading && <Loader2 className="mt-5 h-4 w-4 animate-spin text-muted-foreground" />}
      {error && (
        <p className="mt-4 text-sm text-[color:var(--status-error)]">
          {t(
            "Could not load organization settings.",
            "Organisationseinstellungen konnten nicht geladen werden.",
          )}
        </p>
      )}
      {organization && (
        <div className="mt-4 space-y-3">
          <label className="block text-xs text-muted-foreground">
            {t("Name", "Name")}
            <input
              value={name}
              onChange={(event) => setName(event.target.value)}
              className="mt-1 w-full rounded-md border border-border bg-background/30 px-3 py-2 text-sm text-foreground"
            />
          </label>
          <label className="block text-xs text-muted-foreground">
            {t("Region", "Region")}
            <input
              value={region}
              onChange={(event) => setRegion(event.target.value)}
              className="mt-1 w-full rounded-md border border-border bg-background/30 px-3 py-2 text-sm text-foreground"
            />
          </label>
          <div>
            <TimezoneSelect value={timezone} onChange={setTimezone} />
            <p className="mt-1 text-[11px] text-muted-foreground">
              {t(
                "New agent schedules run in this timezone unless they name another.",
                "Neue Zeitpläne von Agenten laufen in dieser Zeitzone, sofern sie keine andere nennen.",
              )}
            </p>
          </div>
          <dl className="grid grid-cols-2 gap-2 text-xs text-muted-foreground">
            <div>
              <dt>{t("Tenant", "Mandant")}</dt>
              <dd className="mt-0.5 font-mono text-foreground">{organization.slug}</dd>
            </div>
            <div>
              <dt>{t("Tier", "Stufe")}</dt>
              <dd className="mt-0.5 text-foreground">{organization.tier}</dd>
            </div>
          </dl>
          <button
            type="button"
            onClick={save}
            disabled={!name.trim() || !region.trim() || update.isPending}
            className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground disabled:opacity-40"
          >
            {update.isPending ? (
              <Loader2 className="h-3 w-3 animate-spin" />
            ) : (
              <Save className="h-3 w-3" />
            )}
            {t("Save", "Speichern")}
          </button>
        </div>
      )}
    </Panel>
  );
}

// ---------- Mail server (self-service password reset/email confirmation) ----
// The "General tab"/"HireApprovalSetting" this task's brief points to as
// precedent do not exist in this checkout -- settings.tsx has no tabs, just
// a grid of Panels (PilotSetup/OrganizationPanel/BackupPanel above), so this
// section is added as its own top-level Panel, following OrganizationPanel's
// own shape (the nearest ACTUAL structural precedent in this file) instead.
//
// The component/hook shape below mirrors models.tsx's `CompletionKeyPicker`
// (this session's tasks #137-142): `<CredentialPicker>` already covers
// "list this type's credentials + create one inline" (design §6), so this
// component only owns the "which one is bound" write -- here, `PUT
// /settings/organization`'s `active_smtp_credential_id` (Task 3), which is
// deliberately snake_case on the wire (see `OrganizationSettingsDTO`'s own
// comment in lib/hooks.ts). CredentialPicker's <select> has no built-in way
// to go back to "nothing selected" once a value is bound, so the explicit
// "None (disable)" affordance the brief asks for is added alongside it here,
// not inside CredentialPicker itself (a shared, generic component other
// callers -- e.g. a model provider's completion key -- rely on always having
// a credential bound, so "no credential" isn't a state they should gain).
const SMTP_CREDENTIAL_TYPE = "smtp_server";

export function MailServerSetting() {
  const t = useT();
  const { data: organization } = useOrganizationSettings();
  const { data: credentials = [] } = useCredentials(SMTP_CREDENTIAL_TYPE);
  const update = useUpdateOrganizationSettings();
  const testCredential = useTestCredential();
  const [testingId, setTestingId] = useState<string | null>(null);

  const activeId = organization?.active_smtp_credential_id ?? "";

  const setActive = async (credentialId: string) => {
    if (!organization) return;
    try {
      await update.mutateAsync({
        name: organization.name,
        region: organization.region,
        active_smtp_credential_id: credentialId || null,
      });
      toast.success(
        credentialId
          ? t("Mail server updated", "Mailserver aktualisiert")
          : t("Mail server disabled", "Mailserver deaktiviert"),
      );
    } catch (err) {
      toast.error(
        err instanceof Error
          ? err.message
          : t("Could not update the mail server.", "Mailserver konnte nicht aktualisiert werden."),
      );
    }
  };

  const handleTest = async (credential: CredentialDTO) => {
    setTestingId(credential.id);
    try {
      await testCredential.mutateAsync(credential.id);
      toast.success(
        t(`${credential.name} tested successfully`, `${credential.name} erfolgreich getestet`),
      );
    } catch (err) {
      toast.error(t("Test failed", "Test fehlgeschlagen"), {
        description: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setTestingId(null);
    }
  };

  return (
    <Panel id="mail-server" className="p-5">
      <header className="flex items-start gap-3">
        <div className="grid h-9 w-9 place-items-center rounded-md bg-primary/15 text-primary">
          <Mail className="h-4 w-4" />
        </div>
        <div>
          <h3 className="font-serif text-lg">{t("Mail server", "Mailserver")}</h3>
          <p className="mt-0.5 text-xs text-muted-foreground">
            {t(
              "Outbound mail — password reset, email confirmation — is sent through this credential.",
              "Ausgehende E-Mails — Passwort zurücksetzen, E-Mail-Bestätigung — werden über diese Anmeldedaten versendet.",
            )}
          </p>
        </div>
      </header>

      <div className="mt-4 space-y-3">
        <label className="block text-xs text-muted-foreground">
          {t("Active credential", "Aktive Anmeldedaten")}
          <div className="mt-1">
            <CredentialPicker
              credentialType={SMTP_CREDENTIAL_TYPE}
              value={activeId}
              onChange={setActive}
            />
          </div>
        </label>

        {activeId && (
          <button
            type="button"
            onClick={() => setActive("")}
            disabled={update.isPending}
            className="text-[11px] text-muted-foreground underline decoration-dotted underline-offset-2 hover:text-[color:var(--status-error)] disabled:cursor-not-allowed disabled:opacity-50"
          >
            {t("None (disable)", "Keine (deaktivieren)")}
          </button>
        )}

        {credentials.length > 0 && (
          <ul
            aria-label={t("Mail server credentials", "Mailserver-Anmeldedaten")}
            className="space-y-1.5"
          >
            {credentials.map((c) => (
              <li
                key={c.id}
                className="flex items-center justify-between gap-2 rounded-md border border-border bg-background/30 px-3 py-2 text-sm"
              >
                <span className="flex min-w-0 items-center gap-2">
                  {c.id === activeId ? (
                    <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-[color:var(--status-running)]" />
                  ) : (
                    <Circle className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                  )}
                  <span className="truncate">{c.name}</span>
                </span>
                <button
                  type="button"
                  onClick={() => handleTest(c)}
                  disabled={testingId === c.id}
                  className="inline-flex shrink-0 items-center gap-1 rounded-md border border-border bg-background/40 px-2 py-1 text-xs text-muted-foreground hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <RefreshCw className={cn("h-3 w-3", testingId === c.id && "animate-spin")} />
                  {t("Test", "Testen")}
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
    </Panel>
  );
}

// ---------- Copilot (per-person follow-up cap) ----------
const MIN_FOLLOWUPS = 1;
const MAX_FOLLOWUPS = 100;

export function CopilotSettingsPanel() {
  const t = useT();
  const may = useMay();
  const { data } = useCopilotSettings();
  const update = useUpdateCopilotSettings();
  const [draft, setDraft] = useState("");
  useEffect(() => {
    if (data) setDraft(String(data.maxActiveFollowups));
  }, [data]);

  const value = Number(draft);
  const valid = Number.isInteger(value) && value >= MIN_FOLLOWUPS && value <= MAX_FOLLOWUPS;
  const canManage = may("settings:manage");

  const save = async () => {
    try {
      await update.mutateAsync({ maxActiveFollowups: value });
      toast.success(t("Oscar settings updated", "Oscar-Einstellungen aktualisiert"));
    } catch (err) {
      toast.error(
        err instanceof Error
          ? err.message
          : t(
              "Could not update the Oscar settings.",
              "Oscar-Einstellungen konnten nicht aktualisiert werden.",
            ),
      );
    }
  };

  return (
    <Panel id="copilot" className="p-5">
      <h3 className="font-serif text-lg">Oscar</h3>
      <label className="mt-3 block text-xs text-muted-foreground">
        {t("Max. active follow-ups per person", "Max. aktive Wiedervorlagen pro Person")}
        <input
          type="number"
          min={MIN_FOLLOWUPS}
          max={MAX_FOLLOWUPS}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          disabled={!canManage}
          className="mt-1 block w-24 rounded-md border border-border bg-background/40 px-2 py-1 text-sm text-foreground"
        />
      </label>
      <p className="mt-1 text-[11px] text-muted-foreground">
        {t(
          "Between 1 and 100. Lowering it keeps existing follow-ups but blocks new ones above the limit.",
          "Zwischen 1 und 100. Ein niedrigerer Wert behält bestehende Wiedervorlagen, blockiert aber neue über dem Limit.",
        )}
      </p>
      {canManage && (
        <button
          type="button"
          onClick={save}
          disabled={!valid || update.isPending || value === data?.maxActiveFollowups}
          className="mt-3 inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground disabled:opacity-40"
        >
          {update.isPending ? (
            <Loader2 className="h-3 w-3 animate-spin" />
          ) : (
            <Save className="h-3 w-3" />
          )}
          {t("Save", "Speichern")}
        </button>
      )}
      <CopilotAdminSettings />
      <CopilotSkillsSetting />
    </Panel>
  );
}

// ---------- Security (two-factor policy) ----------
type Requirement = TwoFactorPolicyDTO["requirement"];
type PolicyMethod = TwoFactorPolicyDTO["methods"][number];

const REQUIREMENTS: Requirement[] = ["off", "optional", "admins", "everyone"];
const POLICY_METHODS: PolicyMethod[] = ["totp", "email", "passkey"];
const MAX_GRACE_DAYS = 30;

export function TwoFactorPolicyPanel() {
  const t = useT();
  const may = useMay();
  const { data } = useTwoFactorSettings();
  const update = useUpdateTwoFactorSettings();
  const canManage = may("settings:manage");
  const [requirement, setRequirement] = useState<Requirement>("admins");
  const [methods, setMethods] = useState<PolicyMethod[]>([]);
  const [graceDays, setGraceDays] = useState("7");
  const [refusal, setRefusal] = useState<string | null>(null);

  useEffect(() => {
    if (data) {
      setRequirement(data.requirement);
      // A method this server cannot offer (no mail server, no HTTPS) is never
      // used at sign-in and the server refuses to save it, so the form leaves
      // it out; otherwise the default policy could not be saved here.
      setMethods(
        data.methods.filter(
          (m) =>
            (m !== "email" || data.emailAvailable) && (m !== "passkey" || data.passkeyAvailable),
        ),
      );
      setGraceDays(String(data.graceDays));
    }
  }, [data]);

  const requirementText: Record<Requirement, { title: string; description: string }> = {
    off: {
      title: t("Off", "Aus"),
      description: t(
        "Nobody is asked for a second factor. Set-ups are kept.",
        "Niemand wird nach einem zweiten Faktor gefragt. Einrichtungen bleiben erhalten.",
      ),
    },
    optional: {
      title: t("Optional", "Optional"),
      description: t(
        "Members who set up a second factor are asked for it at sign-in.",
        "Wer einen zweiten Faktor eingerichtet hat, wird bei der Anmeldung danach gefragt.",
      ),
    },
    admins: {
      title: t("Administrators", "Administratoren"),
      description: t(
        "Administrators must set one up within the grace period.",
        "Administratoren müssen ihn innerhalb der Übergangsfrist einrichten.",
      ),
    },
    everyone: {
      title: t("Everyone", "Alle"),
      description: t(
        "Every member must set one up within the grace period.",
        "Jedes Mitglied muss ihn innerhalb der Übergangsfrist einrichten.",
      ),
    },
  };

  const grace = Number(graceDays);
  const graceValid = Number.isInteger(grace) && grace >= 0 && grace <= MAX_GRACE_DAYS;
  const lowering =
    data !== undefined &&
    REQUIREMENTS.indexOf(requirement) < REQUIREMENTS.indexOf(data.requirement) &&
    (requirement === "off" || requirement === "optional");

  const toggle = (method: PolicyMethod, on: boolean) => {
    setRefusal(null);
    setMethods((current) =>
      POLICY_METHODS.filter((m) => (m === method ? on : current.includes(m))),
    );
  };

  const save = async () => {
    setRefusal(null);
    try {
      await update.mutateAsync({ requirement, methods, graceDays: grace });
      toast.success(t("Two-factor policy updated", "Zwei-Faktor-Richtlinie aktualisiert"));
    } catch (err) {
      // A refusal (lock-out, no method, no mail server) explains itself.
      setRefusal(
        err instanceof Error
          ? err.message
          : t("Could not save the policy.", "Richtlinie konnte nicht gespeichert werden."),
      );
    }
  };

  return (
    <Panel id="security" className="p-5">
      <header className="flex items-start gap-3">
        <div className="grid h-9 w-9 place-items-center rounded-md bg-primary/15 text-primary">
          <ShieldCheck className="h-4 w-4" />
        </div>
        <div>
          <h3 className="font-serif text-lg">{t("Security", "Sicherheit")}</h3>
          <p className="mt-0.5 text-xs text-muted-foreground">
            {t(
              "Who must confirm their sign-in with a second factor, and how.",
              "Wer die Anmeldung mit einem zweiten Faktor bestätigen muss, und wie.",
            )}
          </p>
        </div>
      </header>

      {!data ? (
        <Loader2 className="mt-5 h-4 w-4 animate-spin text-muted-foreground" />
      ) : (
        <div className="mt-4 space-y-4">
          <fieldset>
            <legend className="text-xs text-muted-foreground">
              {t("Two-factor authentication", "Zwei-Faktor-Authentifizierung")}
            </legend>
            <div className="mt-1.5 space-y-1.5">
              {REQUIREMENTS.map((r) => (
                <label
                  key={r}
                  className="flex items-start gap-2 rounded-md border border-border bg-background/30 px-3 py-2 text-sm"
                >
                  <input
                    type="radio"
                    name="two-factor-requirement"
                    value={r}
                    checked={requirement === r}
                    disabled={!canManage}
                    onChange={() => {
                      setRefusal(null);
                      setRequirement(r);
                    }}
                    className="mt-1"
                  />
                  <span>
                    <span className="block text-foreground">{requirementText[r].title}</span>
                    <span className="block text-[11px] text-muted-foreground">
                      {requirementText[r].description}
                    </span>
                  </span>
                </label>
              ))}
            </div>
          </fieldset>

          {lowering && (
            <p className="rounded-md border border-status-warning/30 bg-status-warning/10 px-3 py-2 text-xs text-foreground">
              {requirement === "off"
                ? t(
                    "Nobody will be asked for a second factor at sign-in. Set-ups are kept, and switching back on asks for them again at once.",
                    "Niemand wird bei der Anmeldung nach einem zweiten Faktor gefragt. Einrichtungen bleiben erhalten, und beim Wiedereinschalten wird sofort wieder danach gefragt.",
                  )
                : t(
                    "Only members who set up a second factor will be asked for it; the others will no longer be asked to set one up.",
                    "Nur wer einen zweiten Faktor eingerichtet hat, wird danach gefragt; die anderen werden nicht mehr zur Einrichtung aufgefordert.",
                  )}
            </p>
          )}

          <fieldset>
            <legend className="text-xs text-muted-foreground">
              {t("Allowed methods", "Erlaubte Methoden")}
            </legend>
            <div className="mt-1.5 space-y-1.5">
              {POLICY_METHODS.map((m) => {
                // Email can be turned off without a mail server, never on;
                // a passkey likewise without a public URL that can carry one.
                const noMail = m === "email" && !data.emailAvailable && !methods.includes(m);
                const noPasskey = m === "passkey" && !data.passkeyAvailable && !methods.includes(m);
                const unavailable = noMail || noPasskey;
                return (
                  <div key={m} className="text-sm">
                    <label className="flex items-center gap-2">
                      <input
                        type="checkbox"
                        checked={methods.includes(m)}
                        disabled={!canManage || unavailable}
                        onChange={(e) => toggle(m, e.target.checked)}
                      />
                      <span className={cn(unavailable && "text-muted-foreground")}>
                        {methodLabel(m, t)}
                      </span>
                    </label>
                    {m === "passkey" && !data.passkeyAvailable && (
                      <p className="ml-6 text-[11px] text-muted-foreground">
                        {t(
                          "Needs HTTPS: the public URL of this installation must start with https:// (localhost works for testing).",
                          "Benötigt HTTPS: Die öffentliche URL dieser Installation muss mit https:// beginnen (localhost geht zum Testen).",
                        )}
                      </p>
                    )}
                    {m === "email" && !data.emailAvailable && (
                      <p className="ml-6 text-[11px] text-muted-foreground">
                        {t(
                          "Needs a mail server. Set one up under Mail server first.",
                          "Benötigt einen Mailserver. Richte zuerst unter Mailserver einen ein.",
                        )}
                      </p>
                    )}
                  </div>
                );
              })}
            </div>
          </fieldset>

          <label className="block text-xs text-muted-foreground">
            {t("Grace period (days)", "Übergangsfrist (Tage)")}
            <input
              type="number"
              min={0}
              max={MAX_GRACE_DAYS}
              value={graceDays}
              disabled={!canManage}
              onChange={(e) => {
                setRefusal(null);
                setGraceDays(e.target.value);
              }}
              className="mt-1 block w-24 rounded-md border border-border bg-background/40 px-2 py-1 text-sm text-foreground"
            />
          </label>
          <p className="-mt-2 text-[11px] text-muted-foreground">
            {t(
              "Between 0 and 30. How long a member may still sign in without a second factor once it is required of them.",
              "Zwischen 0 und 30. Wie lange sich ein Mitglied noch ohne zweiten Faktor anmelden kann, sobald er verlangt wird.",
            )}
          </p>

          {refusal && (
            <p role="alert" className="text-xs text-[color:var(--status-error)]">
              {refusal}
            </p>
          )}

          {canManage && (
            <button
              type="button"
              onClick={save}
              disabled={!graceValid || update.isPending}
              className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground disabled:opacity-40"
            >
              {update.isPending ? (
                <Loader2 className="h-3 w-3 animate-spin" />
              ) : (
                <Save className="h-3 w-3" />
              )}
              {t("Save", "Speichern")}
            </button>
          )}
        </div>
      )}
    </Panel>
  );
}

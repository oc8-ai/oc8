import { LoginFieldInput } from "@/components/connections/login-field-input";
import { Loader2 } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import {
  type Connection,
  type CredentialCheck,
  type Integration,
  type Owner,
  incompleteFields,
  secretRequired,
  useCheckCredential,
  useCreateCredentialConnection,
  useStoredLoginValues,
  useUpdateMyCredential,
  useUpdateOrganisationCredential,
} from "@/lib/connections";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import {
  editedLoginValues,
  emptyRequiredFields,
  initialLoginValues,
  isFieldGroup,
  loginFieldLabel,
  loginFieldLabelOf,
  loginFieldPlaceholder,
  shownFields,
  urlFieldsWithoutScheme,
} from "./login-fields";
import { RequiredMark } from "./required-mark";
import { checkErrorText, checkOkText, incompleteText, noSchemeText, saveErrorText } from "./texts";
import { whereToFind } from "./where-to-find";

const INPUT =
  "w-full min-h-11 rounded-md border border-border bg-background px-3 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2";
const SECONDARY =
  "inline-flex min-h-11 items-center rounded-md border border-border px-4 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:opacity-50";
const PRIMARY =
  "inline-flex min-h-11 items-center rounded-md bg-primary px-4 text-sm font-medium text-primary-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:opacity-50";

type AssistantProps = {
  integration: Integration;
  owner: Owner;
  editCredentialId?: string;
  /** Saved; a new login is handed over, so the caller can choose it. */
  onDone: (created?: Connection) => void;
};

/** Editing waits for the login's stored values, so the form never starts
 *  half empty and a late answer can never overwrite what was typed. */
export function CredentialAssistant(props: AssistantProps) {
  const t = useT();
  const stored = useStoredLoginValues(
    props.editCredentialId,
    props.owner,
    props.integration.credentialType,
  );
  if (!props.editCredentialId) return <CredentialForm {...props} />;
  if (stored.isError)
    return (
      <p role="alert" className="text-sm text-destructive">
        {t(
          "The stored values could not be loaded. Please try again later.",
          "Die gespeicherten Werte konnten nicht geladen werden. Bitte versuch es später erneut.",
        )}
      </p>
    );
  if (!stored.data)
    return (
      <p role="status" className="text-sm text-muted-foreground">
        {t("Loading…", "Wird geladen…")}
      </p>
    );
  return <CredentialForm {...props} stored={stored.data} />;
}

function CredentialForm({
  integration,
  owner,
  editCredentialId,
  stored,
  onDone,
}: AssistantProps & { stored?: Record<string, string> }) {
  const t = useT();
  const { lang } = useLang();
  const [values, setValues] = useState<Record<string, string>>(() => {
    const initial = stored ?? initialLoginValues(integration.credentialFields);
    return Object.fromEntries(
      integration.credentialFields
        .filter((f) => f.kind !== "password")
        .map((f) => [f.key, initial[f.key] ?? ""]),
    );
  });
  const [result, setResult] = useState<CredentialCheck | null>(null);
  // What the new login is called in lists; empty takes the app's name.
  const [name, setName] = useState("");
  // Fields the server refused as empty on the last save (422).
  const [refused, setRefused] = useState<string[]>([]);
  const fields = integration.credentialFields;
  // Editing keeps a stored secret when its field stays empty.
  const emptyRequired = emptyRequiredFields(fields, values, { keepSecrets: !!editCredentialId });
  const noScheme = urlFieldsWithoutScheme(fields, values);
  const labelOf = loginFieldLabelOf(fields, lang);
  const sent = stored ? editedLoginValues(fields, values, stored) : values;
  const check = useCheckCredential();
  const create = useCreateCredentialConnection();
  const updateOrganisation = useUpdateOrganisationCredential();
  const updateMine = useUpdateMyCredential();
  const update = owner === "me" ? updateMine : updateOrganisation;
  const busy = check.isPending || create.isPending || update.isPending;

  const setValue = (key: string, value: string) => {
    setValues((current) => ({ ...current, [key]: value }));
    setRefused((current) => current.filter((k) => k !== key));
    setResult(null);
  };

  // Editing with a secret left empty checks with the stored one -- which the
  // server only sends where the login already goes: a changed value needs
  // the secret typed again, unless its field says it names no account.
  const secretAgain =
    !!stored &&
    fields.some((f) => f.kind === "password" && !(values[f.key] ?? "").trim()) &&
    fields.some(
      (f) =>
        f.kind !== "password" &&
        f.names_account !== false &&
        (values[f.key] ?? "").trim() !== (stored[f.key] ?? "").trim(),
    );
  // Checked only what could be saved: an address without https:// fails the
  // check as "unreachable" while saving refuses it outright.
  const checkable = emptyRequired.length === 0 && noScheme.length === 0 && !secretAgain;
  const secretAgainText = t(
    "Enter the password again to check the changed values.",
    "Gib das Passwort erneut ein, um die geänderten Werte zu prüfen.",
  );

  const runCheck = async () => {
    if (!checkable) return;
    try {
      const outcome = await check.mutateAsync({
        integration: integration.name,
        fieldValues: sent,
        // Editing: a secret left empty is checked with the stored one.
        ...(editCredentialId ? { credentialId: editCredentialId } : {}),
      });
      setResult(outcome);
      // Seen even below a long form, as the list's "Test" shows it.
      if (outcome.ok) toast.success(checkOkText(outcome, t));
      else toast.error(checkErrorText(outcome, t));
    } catch (err) {
      toast.error(secretRequired(err) ? secretAgainText : saveErrorText(err, t, "check", labelOf));
    }
  };

  const save = async () => {
    if (emptyRequired.length > 0 || noScheme.length > 0) return;
    setRefused([]);
    try {
      let created: Connection | undefined;
      if (editCredentialId) await update.mutateAsync({ id: editCredentialId, fieldValues: sent });
      else
        created = await create.mutateAsync({
          integration: integration.name,
          owner,
          fieldValues: sent,
          ...(name.trim() ? { name: name.trim() } : {}),
        });
      toast.success(t(`${integration.label} saved.`, `${integration.label} gespeichert.`));
      onDone(created);
    } catch (err) {
      const missing = incompleteFields(err);
      if (missing) {
        setRefused(missing);
        return;
      }
      toast.error(saveErrorText(err, t, "save", labelOf));
    }
  };

  return (
    <form
      className="space-y-4"
      onSubmit={(event) => {
        event.preventDefault();
        void save();
      }}
    >
      {!editCredentialId && (
        <div className="space-y-1">
          <label htmlFor={`connect-${integration.name}-name`} className="block text-sm font-medium">
            {t("Name", "Name")}
          </label>
          <input
            id={`connect-${integration.name}-name`}
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder={t(
              `e.g. ${integration.label} – sales`,
              `z. B. ${integration.label} – Vertrieb`,
            )}
            className={`${INPUT} placeholder:italic placeholder:text-muted-foreground/60 border-border`}
          />
          <p className="text-xs text-muted-foreground">
            {t(
              "How this connection is listed. Empty: the app's name.",
              "So wird die Verbindung aufgeführt. Leer: der Name der App.",
            )}
          </p>
        </div>
      )}
      {shownFields(fields, values).map((field) => {
        const id = `connect-${integration.name}-${field.key}`;
        const hint = whereToFind(integration.credentialType, field.key);
        const empty = !(values[field.key] ?? "").trim();
        const required = !!field.required && !(editCredentialId && field.kind === "password");
        const invalid =
          (empty && required) || refused.includes(field.key) || noScheme.includes(field);
        return (
          <div key={field.key} className="space-y-1">
            {isFieldGroup(field) ? (
              <p className="text-sm font-medium">{loginFieldLabel(field, lang)}</p>
            ) : (
              <label htmlFor={id} className="block text-sm font-medium">
                {loginFieldLabel(field, lang)}
                {required && <RequiredMark className="ml-0.5" />}
              </label>
            )}
            <LoginFieldInput
              id={id}
              field={field}
              className={`${INPUT} placeholder:italic placeholder:text-muted-foreground/60 ${
                invalid ? "border-amber-500/70" : ""
              }`}
              autoComplete="off"
              required={required}
              aria-invalid={invalid || undefined}
              value={values[field.key] ?? ""}
              placeholder={loginFieldPlaceholder(field, lang)}
              onChange={(next) => setValue(field.key, next)}
            />
            {editCredentialId && field.kind === "password" && (
              <p className="text-xs text-muted-foreground">
                {t(
                  "Leave empty to keep the stored password",
                  "Leer lassen, um das gespeicherte Passwort zu behalten",
                )}
              </p>
            )}
            {hint && (
              <details className="text-xs text-muted-foreground">
                <summary className="cursor-pointer">
                  {t("Where do I find this?", "Wo finde ich das?")}
                </summary>
                <p className="mt-1">{t(hint.en, hint.de)}</p>
              </details>
            )}
          </div>
        );
      })}
      {noScheme.map((field) => (
        <p key={field.key} role="alert" className="text-sm text-amber-600 dark:text-amber-400">
          {noSchemeText(t, loginFieldLabel(field, lang))}
        </p>
      ))}
      {secretAgain && <p className="text-sm text-muted-foreground">{secretAgainText}</p>}
      {refused.length > 0 && (
        <p role="alert" className="text-sm text-amber-600 dark:text-amber-400">
          {incompleteText(t, integration.label, refused.map(labelOf))}
        </p>
      )}
      {result && (
        <p role="status" className={result.ok ? "text-sm" : "text-sm text-destructive"}>
          {result.ok ? checkOkText(result, t) : checkErrorText(result, t)}
        </p>
      )}
      <div className="flex flex-wrap items-center justify-end gap-2">
        {emptyRequired.length > 0 && (
          <span className="mr-auto text-xs text-muted-foreground">
            {t("Fields marked * are required.", "Mit * markierte Felder sind Pflicht.")}
          </span>
        )}
        <button
          type="button"
          onClick={runCheck}
          disabled={busy || !checkable}
          aria-busy={check.isPending || undefined}
          className={`${SECONDARY} gap-2`}
        >
          {check.isPending && <Loader2 className="size-4 animate-spin" aria-hidden />}
          {check.isPending ? t("Checking…", "Prüfe …") : t("Check connection", "Verbindung prüfen")}
        </button>
        <button
          type="submit"
          disabled={busy || emptyRequired.length > 0 || noScheme.length > 0}
          className={PRIMARY}
        >
          {t("Save", "Speichern")}
        </button>
      </div>
    </form>
  );
}

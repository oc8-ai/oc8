// "System verbinden": the one window that connects a system everywhere --
// its login fields, a test of the typed values with a visible result, who
// may use the login, then one call that does the rest. During a hire nothing
// is saved: the tested values go back to the hire, which connects them.
import { CheckCircle2, Loader2, XCircle } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { LoginFieldInput } from "@/components/connections/login-field-input";
import {
  emptyRequiredFields,
  initialLoginValues,
  loginFieldLabel,
  loginFieldPlaceholder,
  shownFields,
  urlFieldsWithoutScheme,
} from "@/components/connections/login-fields";
import { RequiredMark } from "@/components/connections/required-mark";
import { checkErrorText, noSchemeText, saveErrorText } from "@/components/connections/texts";
import { whereToFind } from "@/components/connections/where-to-find";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type { CredentialCheck } from "@/lib/connections";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import {
  type PendingSystemConnect,
  SYSTEM_SCOPES,
  type SystemConnectResult,
  type SystemContext,
  type SystemEntry,
  type SystemScope,
  connectTestFailure,
  firstAllowedScope,
  useCheckSystem,
  useConnectSystem,
  useSystemIcon,
} from "@/lib/systems";
import { connectErrorText, refusalText, scopeLabel } from "./system-texts";

const FOCUS =
  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2";
const INPUT = `w-full min-h-11 rounded-md border border-border bg-background px-3 text-sm placeholder:italic placeholder:text-muted-foreground/60 ${FOCUS}`;
const SECONDARY = `inline-flex min-h-11 items-center gap-2 rounded-md border border-border px-4 text-sm disabled:opacity-50 ${FOCUS}`;
const PRIMARY = `inline-flex min-h-11 items-center gap-2 rounded-md bg-primary px-4 text-sm font-medium text-primary-foreground disabled:opacity-50 ${FOCUS}`;

export interface SystemConnectDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  system: SystemEntry;
  /** Whose view the window is opened from: the agent, or a department. */
  context: SystemContext;
  /** The scope chosen at first, when this caller may use it. */
  defaultScope: SystemScope;
  /** Hire mode: nothing is saved; checked values go to onPending. */
  pending?: boolean;
  onConnected?: (result: SystemConnectResult) => void;
  onPending?: (item: PendingSystemConnect) => void;
}

export function SystemConnectDialog(props: SystemConnectDialogProps) {
  const t = useT();
  const { lang } = useLang();
  const { system } = props;
  const icon = useSystemIcon(props.open ? system.name : null);
  return (
    <Dialog open={props.open} onOpenChange={props.onOpenChange}>
      <DialogContent className="max-h-[90vh] max-w-lg overflow-y-auto">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            {icon.data && <img src={icon.data} alt="" className="size-6 rounded" />}
            {t("Connect {system}", "{system} verbinden").replace("{system}", () => system.label)}
          </DialogTitle>
          {system.summary && (
            <DialogDescription>
              {resolveTranslation(system.summary, system.summaryTranslations, lang)}
            </DialogDescription>
          )}
        </DialogHeader>
        {/* Keyed: another system starts with an empty form. */}
        <ConnectForm key={system.name} {...props} />
      </DialogContent>
    </Dialog>
  );
}

/** The values as one comparable string, key order aside. */
function valuesKey(values: Readonly<Record<string, string>>): string {
  return JSON.stringify(
    Object.keys(values)
      .sort()
      .map((k) => [k, values[k]]),
  );
}

function ConnectForm({
  onOpenChange,
  system,
  context,
  defaultScope,
  pending = false,
  onConnected,
  onPending,
}: SystemConnectDialogProps) {
  const t = useT();
  const { lang } = useLang();
  const fields = system.credentialFields;
  const [values, setValues] = useState<Record<string, string>>(() => initialLoginValues(fields));
  // The last test's outcome and the values it was for: it only counts while
  // the form still holds exactly those values.
  const [tested, setTested] = useState<{ key: string; check: CredentialCheck } | null>(null);
  const [checkError, setCheckError] = useState<string | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [scope, setScope] = useState<SystemScope | null>(() =>
    firstAllowedScope(system, defaultScope),
  );
  const check = useCheckSystem();
  const connect = useConnectSystem();

  const current = valuesKey(values);
  const result = tested?.key === current ? tested.check : null;
  const passed = result?.ok === true;
  const allowed = SYSTEM_SCOPES.filter((s) => system.scopes[s] === null);
  const notes = SYSTEM_SCOPES.map((s) => system.scopes[s]).filter(
    (r): r is "department_has_login" | "org_has_login" =>
      r === "department_has_login" || r === "org_has_login",
  );
  const emptyRequired = emptyRequiredFields(fields, values);
  const noScheme = urlFieldsWithoutScheme(fields, values);
  const testable = emptyRequired.length === 0 && noScheme.length === 0;
  const busy = check.isPending || connect.isPending;
  const canConnect = passed && scope !== null && allowed.includes(scope) && !busy;

  const host = (() => {
    const url = shownFields(fields, values).find((f) => f.kind === "url");
    try {
      return url ? new URL((values[url.key] ?? "").trim()).host || system.label : system.label;
    } catch {
      return system.label;
    }
  })();

  const setValue = (key: string, value: string) => {
    setValues((prev) => ({ ...prev, [key]: value }));
    setCheckError(null);
    setSubmitError(null);
  };

  const runTest = async () => {
    if (!testable || busy) return;
    const key = current;
    setCheckError(null);
    setSubmitError(null);
    try {
      const outcome = await check.mutateAsync({ capa: system.name, fieldValues: values });
      setTested({ key, check: outcome });
    } catch (err) {
      setTested(null);
      setCheckError(saveErrorText(err, t, "check"));
    }
  };

  const submit = async () => {
    if (!canConnect || scope === null) return;
    setSubmitError(null);
    if (pending) {
      onPending?.({
        capa: system.name,
        fieldValues: values,
        scope,
        label: system.label,
        toolKey: system.toolKey,
      });
      onOpenChange(false);
      return;
    }
    try {
      const outcome = await connect.mutateAsync({
        capa: system.name,
        fieldValues: values,
        scope,
        ...context,
      });
      toast.success(
        t("{system} is connected.", "{system} ist verbunden.").replace(
          "{system}",
          () => system.label,
        ),
      );
      onConnected?.(outcome);
      onOpenChange(false);
    } catch (err) {
      const failed = connectTestFailure(err);
      // The server's own test failed: these values no longer count as tested.
      if (failed) setTested({ key: current, check: failed });
      else setSubmitError(connectErrorText(err, t));
    }
  };

  const statusText = check.isPending
    ? t("Checking the connection to {host} …", "Prüfe Verbindung zu {host} …").replace(
        "{host}",
        () => host,
      )
    : checkError
      ? checkError
      : result
        ? result.ok
          ? result.label
            ? t("Connected as {name}", "Verbunden als {name}").replace(
                "{name}",
                () => result.label ?? "",
              )
            : t("Connected", "Verbunden")
          : checkErrorText(result, t)
        : null;
  const statusTone = check.isPending
    ? "text-muted-foreground"
    : result?.ok
      ? "text-emerald-700 dark:text-emerald-400"
      : "text-destructive";

  return (
    <form
      className="space-y-5"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      <div className="space-y-4">
        {shownFields(fields, values).map((field) => {
          const id = `system-${system.name}-${field.key}`;
          const hint = whereToFind(system.credentialType, field.key);
          const invalid = noScheme.includes(field);
          return (
            <div key={field.key} className="space-y-1">
              <label htmlFor={id} className="block text-sm font-medium">
                {loginFieldLabel(field, lang)}
                {field.required && <RequiredMark className="ml-0.5" />}
              </label>
              <LoginFieldInput
                id={id}
                field={field}
                className={`${INPUT} ${invalid ? "border-amber-500/70" : ""}`}
                autoComplete="off"
                required={!!field.required}
                aria-invalid={invalid || undefined}
                aria-describedby={hint ? `${id}-hint` : undefined}
                value={values[field.key] ?? ""}
                placeholder={loginFieldPlaceholder(field, lang)}
                onChange={(next) => setValue(field.key, next)}
              />
              {hint && (
                <p id={`${id}-hint`} className="text-xs text-muted-foreground">
                  {t(hint.en, hint.de)}
                </p>
              )}
            </div>
          );
        })}
        {noScheme.map((field) => (
          <p key={field.key} role="alert" className="text-sm text-amber-600 dark:text-amber-400">
            {noSchemeText(t, loginFieldLabel(field, lang))}
          </p>
        ))}
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <button
          type="button"
          onClick={() => void runTest()}
          disabled={!testable || busy}
          aria-busy={check.isPending || undefined}
          className={SECONDARY}
        >
          {check.isPending && <Loader2 className="size-4 animate-spin" aria-hidden />}
          {t("Test connection", "Verbindung testen")}
        </button>
        <p
          role="status"
          aria-live="polite"
          className={`flex min-w-0 flex-1 items-center gap-1.5 text-sm ${statusTone}`}
        >
          {statusText && !check.isPending && result?.ok && (
            <CheckCircle2 className="size-4 shrink-0" aria-hidden />
          )}
          {statusText && !check.isPending && !result?.ok && (
            <XCircle className="size-4 shrink-0" aria-hidden />
          )}
          {statusText && <span>{statusText}</span>}
        </p>
      </div>

      <fieldset className="space-y-2">
        <legend className="mb-1 text-sm font-medium">
          {t("Who may use it?", "Wer darf es nutzen?")}
        </legend>
        {allowed.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            {t(
              "You may not connect this system here. Ask an administrator.",
              "Du darfst dieses System hier nicht verbinden. Frag eine Administratorin oder einen Administrator.",
            )}
          </p>
        ) : (
          allowed.map((option) => {
            const id = `system-${system.name}-scope-${option}`;
            return (
              <div key={option} className="flex items-center gap-2">
                <input
                  id={id}
                  type="radio"
                  name={`system-${system.name}-scope`}
                  value={option}
                  checked={scope === option}
                  onChange={() => {
                    setScope(option);
                    setSubmitError(null);
                  }}
                  className={`size-4 accent-primary ${FOCUS}`}
                />
                <label htmlFor={id} className="text-sm">
                  {scopeLabel(option, t)}
                </label>
              </div>
            );
          })
        )}
        {notes.map((reason) => (
          <p key={reason} className="text-xs text-muted-foreground">
            {refusalText(reason, t)}
          </p>
        ))}
      </fieldset>

      {submitError && (
        <p role="alert" className="text-sm text-destructive">
          {submitError}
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
          onClick={() => onOpenChange(false)}
          disabled={connect.isPending}
          className={SECONDARY}
        >
          {t("Cancel", "Abbrechen")}
        </button>
        <button
          type="submit"
          disabled={!canConnect}
          aria-busy={connect.isPending || undefined}
          className={PRIMARY}
        >
          {connect.isPending && <Loader2 className="size-4 animate-spin" aria-hidden />}
          {pending ? t("Use when hiring", "Beim Einstellen verbinden") : t("Connect", "Verbinden")}
        </button>
      </div>
    </form>
  );
}

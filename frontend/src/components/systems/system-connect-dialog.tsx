// "System verbinden": the one window that connects a system everywhere --
// its login fields, a test of the typed values with a visible result, who
// may use the login, then one call that does the rest. During a hire nothing
// is saved: the tested values go back to the hire, which connects them.
// Opened without a system, it first shows the gallery to pick one.
import { CheckCircle2, Loader2, XCircle } from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { LoginFieldInput } from "@/components/connections/login-field-input";
import {
  emptyRequiredFields,
  initialLoginValues,
  isFieldGroup,
  loginFieldLabel,
  loginFieldLabelOf,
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
import {
  WorldSwitchOn,
  WorldSwitchOnHeader,
  type WorldSwitchOnProps,
} from "@/components/world/world-switch-on";
import type { CredentialCheck } from "@/lib/connections";
import { useShown } from "@/hooks/use-shown";
import { useDepartments } from "@/lib/hooks";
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
  offeredEntry,
  useCheckSystem,
  useConnectSystem,
  useSystemIcon,
  useSystems,
  useSystemsByDepartment,
} from "@/lib/systems";
import { loginChoice, useMayManageWorld, useWorldSources } from "@/lib/world-api";
import { type GallerySystem, SystemGallery } from "./system-gallery";
import { connectErrorText, refusalText, scopeLabel } from "./system-texts";

const FOCUS =
  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2";
const INPUT = `w-full min-h-11 rounded-md border border-border bg-background px-3 text-sm placeholder:italic placeholder:text-muted-foreground/60 ${FOCUS}`;
const SECONDARY = `inline-flex min-h-11 items-center gap-2 rounded-md border border-border px-4 text-sm disabled:opacity-50 ${FOCUS}`;
const PRIMARY = `inline-flex min-h-11 items-center gap-2 rounded-md bg-primary px-4 text-sm font-medium text-primary-foreground disabled:opacity-50 ${FOCUS}`;

export interface SystemConnectDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The system to connect. Without one the window starts with the gallery
   *  of systems it can connect in this context. */
  system?: SystemEntry;
  /** Whose view the window is opened from: the agent, a department, or
   *  neither (Connections: a department is asked for when needed). */
  context: SystemContext;
  /** The scope chosen at first, when this caller may use it. */
  defaultScope: SystemScope;
  /** Hire mode: nothing is saved; checked values go to onPending. */
  pending?: boolean;
  onConnected?: (result: SystemConnectResult) => void;
  /** Part of hiring an agent, as `pending` is: the window closes once the
   *  system is connected, without offering the company overview. */
  hiring?: boolean;
  onPending?: (item: PendingSystemConnect) => void;
  /** Gallery only: a system this context already uses or has a login for is
   *  handed here (and the window closes) instead of being connected again. */
  onPickConnected?: (entry: SystemEntry) => void;
  /** Gallery only: the systems already in use here, marked as such. */
  inUse?: (entry: SystemEntry) => boolean;
}

const noScopeText = (t: (en: string, de: string) => string) =>
  t(
    "You may not connect this system here. Ask an administrator.",
    "Du darfst dieses System hier nicht verbinden. Frag eine Administratorin oder einen Administrator.",
  );

export function SystemConnectDialog(props: SystemConnectDialogProps) {
  const t = useT();
  const { lang } = useLang();
  const [picked, setPicked] = useState<SystemEntry | null>(null);
  // Connected for the organisation: the overview is offered as one more step.
  const [overview, setOverview] = useState<Omit<WorldSwitchOnProps, "onDone"> | null>(null);
  // A closed window starts over with the gallery.
  useEffect(() => {
    if (!props.open) {
      setPicked(null);
      setOverview(null);
    }
  }, [props.open]);
  const system = props.system ?? picked;
  const icon = useSystemIcon(props.open && system ? system.name : null);

  if (overview) {
    return (
      <Dialog open={props.open} onOpenChange={props.onOpenChange}>
        <DialogContent className="max-h-[90vh] max-w-lg overflow-y-auto">
          <WorldSwitchOnHeader system={overview.system} />
          <WorldSwitchOn {...overview} onDone={() => props.onOpenChange(false)} />
        </DialogContent>
      </Dialog>
    );
  }

  if (!system) {
    return (
      <Dialog open={props.open} onOpenChange={props.onOpenChange}>
        <DialogContent className="max-h-[90vh] max-w-3xl overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{t("Connect a system", "System verbinden")}</DialogTitle>
            <DialogDescription>
              {t(
                "Pick the system to connect. You enter its login next.",
                "Wähle das System, das du verbinden willst. Danach gibst du seinen Zugang ein.",
              )}
            </DialogDescription>
          </DialogHeader>
          {props.open && (
            <SystemPicker
              context={props.context}
              inUse={props.inUse}
              onPickConnected={
                props.onPickConnected &&
                ((entry) => {
                  props.onPickConnected?.(entry);
                  props.onOpenChange(false);
                })
              }
              onPick={setPicked}
            />
          )}
        </DialogContent>
      </Dialog>
    );
  }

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
        <ConnectForm
          key={system.name}
          {...props}
          system={system}
          onBack={props.system ? undefined : () => setPicked(null)}
          onOverview={setOverview}
        />
      </DialogContent>
    </Dialog>
  );
}

/** The gallery of systems the window can connect in this context. */
function SystemPicker({
  context,
  inUse,
  onPickConnected,
  onPick,
}: {
  context: SystemContext;
  inUse?: (entry: SystemEntry) => boolean;
  onPickConnected?: (entry: SystemEntry) => void;
  onPick: (entry: SystemEntry) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const catalogue = useSystems(context);
  const entries = Array.isArray(catalogue.data)
    ? catalogue.data.filter((entry) => entry.connectVia === "window")
    : [];
  // Already here: handed back, not connected a second time.
  const handedBack = (entry: SystemEntry) =>
    !!onPickConnected && ((inUse?.(entry) ?? false) || entry.connectedScope !== null);

  if (catalogue.isLoading) {
    return (
      <p className="text-sm text-muted-foreground">
        {t("Loading systems …", "Systeme werden geladen …")}
      </p>
    );
  }
  if (entries.length === 0) {
    return (
      <p className="text-sm text-muted-foreground">
        {t("There is no system to connect here.", "Hier gibt es kein System zum Verbinden.")}
      </p>
    );
  }

  const systems: GallerySystem[] = entries.map((entry) => ({
    entry,
    key: entry.toolKey,
    label: entry.label,
    summary: resolveTranslation(entry.summary, entry.summaryTranslations, lang),
    category: entry.category,
    inUse: inUse?.(entry) ?? false,
    pending: false,
    muted:
      !handedBack(entry) && firstAllowedScope(offeredEntry(entry, context), "agent") === null
        ? noScopeText(t)
        : undefined,
  }));

  return (
    <SystemGallery
      systems={systems}
      onPick={(system) => {
        const entry = system.entry;
        if (!entry) return;
        if (handedBack(entry)) onPickConnected?.(entry);
        else onPick(entry);
      }}
    />
  );
}

/** Which department gets the login, when the window has none in its
 *  context: only those where this caller may connect it for the department. */
function DepartmentPicker({
  system,
  value,
  onChange,
}: {
  system: SystemEntry;
  value: string;
  onChange: (departmentId: string) => void;
}) {
  const t = useT();
  const { data: page, isLoading } = useDepartments({ pageSize: 200 });
  const candidates = (page?.items ?? []).filter(
    (department) => department.kind !== "personal" && !department.deletedAt,
  );
  const perDepartment = useSystemsByDepartment(candidates.map((department) => department.id));
  const allowed = candidates.filter(
    (department) =>
      perDepartment.data[department.id]?.find((entry) => entry.name === system.name)?.scopes
        .department === null,
  );
  const loading = isLoading || perDepartment.isLoading;
  // A department that may no longer get the login is not kept chosen.
  const stale = !loading && value !== "" && !allowed.some((d) => d.id === value);
  useEffect(() => {
    if (stale) onChange("");
  }, [stale, onChange]);

  const id = `system-${system.name}-department`;
  if (!loading && allowed.length === 0) {
    return (
      <p className="text-sm text-muted-foreground">
        {t(
          "No department can get a login for this system.",
          "Keine Abteilung kann einen Zugang zu diesem System bekommen.",
        )}
      </p>
    );
  }
  return (
    <div className="space-y-1 pl-6">
      <label htmlFor={id} className="block text-sm font-medium">
        {t("Which department?", "Welche Abteilung?")}
      </label>
      <select
        id={id}
        value={value}
        disabled={loading}
        onChange={(event) => onChange(event.target.value)}
        className={INPUT}
      >
        <option value="">{t("Choose a department", "Abteilung wählen")}</option>
        {allowed.map((department) => (
          <option key={department.id} value={department.id}>
            {department.name}
          </option>
        ))}
      </select>
    </div>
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
  open,
  onOpenChange,
  system,
  context,
  defaultScope,
  pending = false,
  hiring = false,
  onConnected,
  onPending,
  onBack,
  onOverview,
}: SystemConnectDialogProps & {
  system: SystemEntry;
  onBack?: () => void;
  onOverview: (step: Omit<WorldSwitchOnProps, "onDone">) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const fields = system.credentialFields;
  const [values, setValues] = useState<Record<string, string>>(() => initialLoginValues(fields));
  // The last test's outcome and the values it was for: it only counts while
  // the form still holds exactly those values.
  const [tested, setTested] = useState<{ key: string; check: CredentialCheck } | null>(null);
  const [checkError, setCheckError] = useState<string | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const offered = offeredEntry(system, context, pending);
  const [scope, setScope] = useState<SystemScope | null>(() =>
    firstAllowedScope(offered, defaultScope),
  );
  // Connections has no department in its context: the window asks.
  const [departmentId, setDepartmentId] = useState("");
  const check = useCheckSystem();
  const connect = useConnectSystem();
  const mayAddToOverview = useMayManageWorld() && !!system.world && !pending && !hiring;
  const sources = useWorldSources(mayAddToOverview);
  const shown = useShown(open);

  const labelOf = loginFieldLabelOf(fields, lang);
  const current = valuesKey(values);
  const result = tested?.key === current ? tested.check : null;
  const passed = result?.ok === true;
  const allowed = SYSTEM_SCOPES.filter((s) => offered.scopes[s] === null);
  const notes = SYSTEM_SCOPES.map((s) => system.scopes[s]).filter(
    (r): r is "department_has_login" | "org_has_login" =>
      r === "department_has_login" || r === "org_has_login",
  );
  const emptyRequired = emptyRequiredFields(fields, values);
  const noScheme = urlFieldsWithoutScheme(fields, values);
  const testable = emptyRequired.length === 0 && noScheme.length === 0;
  const busy = check.isPending || connect.isPending;
  const askDepartment =
    !pending && scope === "department" && !context.departmentId && !context.agentId;
  const canConnect =
    passed &&
    scope !== null &&
    allowed.includes(scope) &&
    (!askDepartment || departmentId !== "") &&
    !busy;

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
      setCheckError(saveErrorText(err, t, "check", labelOf));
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
        ...(askDepartment ? { departmentId } : {}),
      });
      toast.success(
        t("{system} is connected.", "{system} ist verbunden.").replace(
          "{system}",
          () => system.label,
        ),
      );
      onConnected?.(outcome);
      // Closed meanwhile: whatever this window shows now is not for this system.
      if (!shown.current) return;
      const { connectionId, credential } = outcome;
      const added =
        Array.isArray(sources.data) &&
        sources.data.some((source) => source.connectionId === connectionId);
      if (mayAddToOverview && outcome.scope === "org" && connectionId && !added) {
        onOverview({
          connectionId,
          system: system.label,
          login: loginChoice(credential),
          loginName: credential.accountLabel,
        });
      } else {
        onOpenChange(false);
      }
    } catch (err) {
      const failed = connectTestFailure(err);
      // The server's own test failed: these values no longer count as tested.
      if (failed) setTested({ key: current, check: failed });
      else setSubmitError(connectErrorText(err, t, labelOf));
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
              {isFieldGroup(field) ? (
                <p className="text-sm font-medium">{loginFieldLabel(field, lang)}</p>
              ) : (
                <label htmlFor={id} className="block text-sm font-medium">
                  {loginFieldLabel(field, lang)}
                  {field.required && <RequiredMark className="ml-0.5" />}
                </label>
              )}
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
        {askDepartment && (
          <DepartmentPicker
            system={system}
            value={departmentId}
            onChange={(next) => {
              setDepartmentId(next);
              setSubmitError(null);
            }}
          />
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
        {onBack && (
          <button type="button" onClick={onBack} disabled={connect.isPending} className={SECONDARY}>
            {t("Back", "Zurück")}
          </button>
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

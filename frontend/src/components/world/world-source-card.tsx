// The systems of the company overview on Connections: how each one stands,
// what to do about a problem, and those that could still be added.
import { useState } from "react";
import { toast } from "sonner";

import { Panel } from "@/components/app-shell";
import { fill } from "@/components/connections/texts";
import { LoadFailed, Warning } from "@/components/data-rights/states";
import { Button } from "@/components/ui/button";
import { Progress } from "@/components/ui/progress";
import { useConfirm } from "@/hooks/use-confirm";
import { type Connection, useOrganisationConnections } from "@/lib/connections";
import { areaList, nameSharedText, refusalCode, useSystemReleases } from "@/lib/data-rights-api";
import { useMcpConnections } from "@/lib/hooks";
import { useLang, useT } from "@/lib/i18n";
import { type SystemEntry, useSystems } from "@/lib/systems";
import {
  type SourceChange,
  type WorldSource,
  loginChoice,
  useChangeSource,
  useMayManageWorld,
  useSwitchOffSource,
  useWorldSources,
} from "@/lib/world-api";
import { NotReleased, WorldSwitchOnDialog, type WorldSwitchOnProps } from "./world-switch-on";
import { formatWhen, problemText, progressText, worldErrorText } from "./world-texts";

const SELECT =
  "min-h-9 min-w-0 rounded-md border border-border bg-background px-2 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

function LoginSelect({
  system,
  logins,
  value,
  onChange,
}: {
  system: string;
  logins: Connection[];
  value: string;
  onChange: (id: string) => void;
}) {
  const t = useT();
  return (
    <select
      aria-label={fill(t("Login for {system}", "Zugang für {system}"), { system })}
      value={value}
      onChange={(event) => onChange(event.target.value)}
      className={SELECT}
    >
      <option value="">{t("Choose a login", "Zugang wählen")}</option>
      {logins.map((login) => (
        <option key={login.id} value={login.id}>
          {login.accountLabel}
        </option>
      ))}
    </select>
  );
}

function stateText(source: WorldSource, t: (en: string, de: string) => string): string {
  switch (source.state) {
    case "filling":
      return t("Being read", "Wird eingelesen");
    case "live":
      return t("Running", "Läuft");
    case "paused":
      return t("Paused", "Pausiert");
    case "failed":
      return t("Stopped", "Angehalten");
  }
}

function WhoSeesNow({ toolKey }: { toolKey: string }) {
  const t = useT();
  const { data } = useSystemReleases(toolKey);
  if (!data) return null;
  if (data.nameShared) return <Warning>{nameSharedText(t)}</Warning>;
  if (data.departments.length === 0) return <NotReleased />;
  return (
    <p className="text-xs text-muted-foreground">
      {fill(t("Who sees it: {departments}", "Wer es sieht: {departments}"), {
        departments: data.departments
          .map((one) => `${one.name} (${areaList(one.areas, t)})`)
          .join(", "),
      })}
    </p>
  );
}

export function WorldSourceCard({
  source,
  label,
  logins,
  onLogin,
}: {
  source: WorldSource;
  label: string;
  /** The organisation's logins to this system. */
  logins: Connection[];
  /** Another login was chosen: what it means is shown before it is used. */
  onLogin: (login: Connection) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const change = useChangeSource(source.id);
  const off = useSwitchOffSource(source.id);
  const { confirm, ConfirmDialog } = useConfirm();
  const [chosen, setChosen] = useState("");
  const busy = change.isPending || off.isPending;
  const failed = source.state === "failed";
  const running = source.state === "filling" || source.state === "live";
  const manyGone = source.problem === "many_gone";
  const others = logins.filter(
    (one) => one.id !== source.credentialId && one.id !== source.oauthConnectionId,
  );
  const next = others.find((one) => one.id === chosen);
  const error = change.error ?? off.error;
  const percent =
    source.total !== null && source.total > 0
      ? Math.min(100, Math.round((source.done / source.total) * 100))
      : null;

  // The card goes with its system, so it cannot say this itself.
  const lost = (failure: unknown) => {
    if (refusalCode(failure) === "unknown_source") toast.error(worldErrorText(failure, t));
  };
  const switchOff = async () => {
    const ok = await confirm({
      title: fill(
        t(
          "Take {system} out of the company overview?",
          "{system} aus der Firmenübersicht entfernen?",
        ),
        { system: label },
      ),
      description: t(
        "The records disappear from the overview. What people corrected is kept and counts again if you add the system again. Nothing changes in the system itself, and it stays connected.",
        "Die Datensätze verschwinden aus der Übersicht. Korrekturen bleiben gespeichert und gelten wieder, wenn du das System neu aufnimmst. Im System selbst ändert sich nichts, und es bleibt verbunden.",
      ),
      confirmLabel: t("Switch off", "Ausschalten"),
      cancelLabel: t("Cancel", "Abbrechen"),
    });
    if (!ok) return;
    change.reset();
    try {
      await off.mutateAsync();
      toast.success(t("Done.", "Erledigt."));
    } catch (failure) {
      lost(failure);
    }
  };
  const set = (body: SourceChange) => {
    off.reset();
    change.mutateAsync(body).catch(lost);
  };

  return (
    <li aria-label={label} className="space-y-2 py-3">
      {ConfirmDialog}
      <div className="flex flex-wrap items-center gap-2">
        <div className="min-w-0 flex-1">
          <p className="truncate text-sm font-medium">{label}</p>
          <p className="text-xs text-muted-foreground">
            {[
              stateText(source, t),
              source.login && fill(t("Login: {name}", "Zugang: {name}"), { name: source.login }),
              source.updatedAt &&
                fill(t("Last update: {when}", "Letzte Aktualisierung: {when}"), {
                  when: formatWhen(source.updatedAt, lang),
                }),
            ]
              .filter(Boolean)
              .join(" · ")}
          </p>
        </div>
        {running && (
          <Button
            size="sm"
            variant="outline"
            disabled={busy}
            aria-label={fill(t("Pause {system}", "{system} pausieren"), { system: label })}
            onClick={() => set({ paused: true })}
          >
            {t("Pause", "Pausieren")}
          </Button>
        )}
        {/* Without a login there is nothing to go on with. */}
        {(source.state === "paused" || failed) && source.login !== null && !manyGone && (
          <Button
            size="sm"
            disabled={busy}
            aria-label={fill(
              failed
                ? t("Try {system} again", "{system} erneut versuchen")
                : t("Continue {system}", "{system} fortsetzen"),
              { system: label },
            )}
            onClick={() => set({ paused: false })}
          >
            {failed ? t("Try again", "Erneut versuchen") : t("Continue", "Fortsetzen")}
          </Button>
        )}
        <Button
          size="sm"
          variant="outline"
          disabled={busy}
          aria-label={fill(t("Switch off {system}", "{system} ausschalten"), { system: label })}
          onClick={() => void switchOff()}
        >
          {t("Switch off", "Ausschalten")}
        </Button>
      </div>

      {source.state === "filling" && (
        <div className="space-y-1">
          {percent !== null && (
            <Progress
              value={percent}
              aria-label={fill(t("Progress of {system}", "Fortschritt von {system}"), {
                system: label,
              })}
              className="h-1.5"
            />
          )}
          <p className="text-xs tabular-nums text-muted-foreground">
            {progressText(source, t, lang)}
          </p>
        </div>
      )}
      {source.problem !== null && (
        <Warning>
          <p>{problemText(source.problem, t, { system: label, retries: running })}</p>
          {manyGone && (
            <div className="flex flex-wrap gap-2 pt-1">
              <Button
                size="sm"
                variant="outline"
                disabled={busy}
                aria-label={`${t("Yes, remove them here too", "Ja, hier auch entfernen")}: ${label}`}
                onClick={() => set({ confirmGone: true })}
              >
                {t("Yes, remove them here too", "Ja, hier auch entfernen")}
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={busy}
                aria-label={`${t("Read again, remove nothing", "Neu einlesen, nichts entfernen")}: ${label}`}
                onClick={() => set({ paused: false })}
              >
                {t("Read again, remove nothing", "Neu einlesen, nichts entfernen")}
              </Button>
            </div>
          )}
        </Warning>
      )}
      {(failed || source.login === null) && others.length > 0 && (
        <div className="flex flex-wrap items-center gap-2">
          <LoginSelect system={label} logins={others} value={next?.id ?? ""} onChange={setChosen} />
          <Button
            size="sm"
            variant="outline"
            disabled={!next || busy}
            onClick={() => next && onLogin(next)}
          >
            {t("Use this login", "Diesen Zugang nutzen")}
          </Button>
        </div>
      )}
      <WhoSeesNow toolKey={source.name} />
      {error && (
        <p role="alert" className="text-xs text-destructive">
          {worldErrorText(error, t)}
        </p>
      )}
    </li>
  );
}

/** A connected system that is not in the overview: "Not now" is not for ever. */
function NotAddedRow({
  system,
  logins,
  onAdd,
}: {
  system: SystemEntry;
  logins: Connection[];
  onAdd: (login: Connection) => void;
}) {
  const t = useT();
  const [chosen, setChosen] = useState("");
  const login = logins.length === 1 ? logins[0] : logins.find((one) => one.id === chosen);
  return (
    <li aria-label={system.label} className="flex flex-wrap items-center gap-2 py-3">
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm font-medium">{system.label}</p>
        <p className="text-xs text-muted-foreground">
          {t("Not in the company overview", "Nicht in der Firmenübersicht")}
        </p>
      </div>
      {logins.length > 1 && (
        <LoginSelect
          system={system.label}
          logins={logins}
          value={login?.id ?? ""}
          onChange={setChosen}
        />
      )}
      <Button
        size="sm"
        variant="outline"
        disabled={!login}
        aria-label={fill(t("Add {system}", "{system} aufnehmen"), { system: system.label })}
        onClick={() => login && onAdd(login)}
      >
        {t("Add", "Aufnehmen")}
      </Button>
    </li>
  );
}

const listed = <T,>(data: T[] | undefined): T[] => (Array.isArray(data) ? data : []);

/** Shows nothing without the permission, or without a system for it. */
export function WorldSources() {
  const t = useT();
  const may = useMayManageWorld();
  return may ? <Sources title={t("Company overview", "Firmenübersicht")} /> : null;
}

function Sources({ title }: { title: string }) {
  const sources = useWorldSources();
  const catalogue = useSystems({});
  const connected = useMcpConnections();
  const organisation = useOrganisationConnections(true);
  const systems = listed(catalogue.data);
  const connections = listed(connected.data);
  const logins = listed(organisation.data);
  // Held here: the row it was opened from may go while it still has to say
  // why something failed.
  const [step, setStep] = useState<Omit<WorldSwitchOnProps, "onDone"> | null>(null);

  const loginsOf = (system: SystemEntry | undefined) =>
    logins.filter((one) => system !== undefined && one.integration === system.name);
  const systemOf = (source: WorldSource) => {
    // By its capa: the connection may have been renamed.
    const capa = connections.find((one) => one.id === source.connectionId)?.pluginName;
    return systems.find((one) => (capa ? one.name === capa : one.toolKey === source.name));
  };
  const rows = listed(sources.data);
  const added = new Set(rows.map((one) => one.connectionId));
  // Only once the list is there: a system in it must not be offered again.
  const missing = Array.isArray(sources.data)
    ? connections.flatMap((connection) => {
        const system = systems.find(
          (one) => one.world && one.enabled && one.name === connection.pluginName,
        );
        return system && !added.has(connection.id) && loginsOf(system).length > 0
          ? [{ system, connection }]
          : [];
      })
    : [];

  const lists = [sources, catalogue, connected, organisation];
  // One that is read again after a failure still counts as failed: the panel
  // must not go away under the button.
  const failed = lists.filter(
    (one) => one.isError || (one.data === undefined && one.errorUpdateCount > 0),
  );
  const loading = lists.some((one) => one.isLoading && !failed.includes(one));
  const nothing = rows.length === 0 && missing.length === 0;
  // Most organisations have nothing here: no panel until it is known.
  if (nothing && !step && (loading || failed.length === 0)) return null;
  return (
    <Panel className="px-4 py-3">
      <section aria-label={title}>
        <h3 className="text-sm font-medium">{title}</h3>
        {failed.length > 0 && (
          <LoadFailed
            outdated={failed.every((one) => one.data !== undefined)}
            onRetry={() => failed.forEach((one) => void one.refetch())}
          />
        )}
        {step && <WorldSwitchOnDialog {...step} onDone={() => setStep(null)} />}
        <ul className="divide-y divide-border/60">
          {rows.map((source) => {
            const system = systemOf(source);
            return (
              <WorldSourceCard
                key={source.id}
                source={source}
                label={system?.label ?? source.name}
                logins={loginsOf(system)}
                onLogin={(login) =>
                  setStep({
                    connectionId: source.connectionId,
                    sourceId: source.id,
                    system: system?.label ?? source.name,
                    login: loginChoice(login),
                    loginName: login.accountLabel,
                  })
                }
              />
            );
          })}
          {missing.map(({ system, connection }) => (
            <NotAddedRow
              key={connection.id}
              system={system}
              logins={loginsOf(system)}
              onAdd={(login) =>
                setStep({
                  connectionId: connection.id,
                  system: system.label,
                  login: loginChoice(login),
                  loginName: login.accountLabel,
                })
              }
            />
          ))}
        </ul>
      </section>
    </Panel>
  );
}

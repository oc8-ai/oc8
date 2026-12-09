import { useState } from "react";
import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { BasicSettingTiles } from "@/components/guardrails/basic-setting-tiles";
import { api } from "@/lib/api";
import { usePublishHireFollowUps } from "@/lib/agent-versions";
import type { AgentGuardrails, BasicSetting } from "@/lib/guardrail-rules";
import { guardrailKeys, setForSave } from "@/lib/guardrails-api";
import { useT } from "@/lib/i18n";
import { useDepartmentTools, useMcpConnections, useSetDepartmentTools } from "@/lib/hooks";
import { useQueryClient } from "@tanstack/react-query";

/** A frame entry as assignment only: on, all rights, its default login
 *  kept. A shared department's frame takes no limits any more
 *  (`guardrails_live_on_agents`); each agent's rules hold them. */
function assignment(raw: Record<string, unknown> | undefined, enabled: boolean) {
  const login = raw?.default_connection_id;
  return {
    enabled,
    read: true,
    modify: true,
    default_connection_id: typeof login === "string" && login ? login : null,
  };
}

/** Switches a just-connected tool on for the department and asks how far
 * the agent just hired may go on its own: the "Was darf er?" basic setting
 * (Vorsichtig / Ausgewogen / Selbstständig), saved on the agent's rules and
 * published with the hire. Single actions and own words are set later on
 * the agent's page. Without an agent (a resumed onboarding) it only
 * switches the tool on.
 *
 * `PUT /departments/{id}/tools` REPLACES the entire `tools` dict server-side
 * -- it does not merge/patch. So `save` below spreads the existing
 * `existing?.tools` into the outgoing body before adding the new entry;
 * dropping that spread would silently delete every other tool already
 * granted to this department. */
export function GuardrailsStep({
  departmentId,
  connectionId,
  agent,
  onDone,
}: {
  departmentId: string;
  connectionId: string;
  agent?: { id: string; currentVersionNo?: number | null } | null;
  onDone: () => void;
}) {
  const t = useT();
  const qc = useQueryClient();
  const {
    data: existing,
    isLoading: toolsLoading,
    isError: toolsErrored,
    error: toolsError,
    refetch: refetchTools,
  } = useDepartmentTools(departmentId);
  const { data: connections = [] } = useMcpConnections();
  const setTools = useSetDepartmentTools(departmentId);
  const publish = usePublishHireFollowUps();
  const [basic, setBasic] = useState<BasicSetting>("ausgewogen");
  const [saving, setSaving] = useState(false);

  const connection = connections.find((c) => c.id === connectionId);

  // Gate the whole panel -- and, critically, the Continue button -- on the
  // existing tool frame having actually loaded, successfully. Rendering the
  // button before `existing` resolves (still loading) or after the fetch
  // fails (isError) would let `save` run with `existing?.tools` still
  // undefined, silently dropping every already-granted tool from the PUT
  // body -- the exact regression this step exists to prevent.
  if (toolsLoading) {
    return (
      <Panel className="space-y-4 p-6">
        <p className="text-sm text-muted-foreground">{t("Loading…", "Wird geladen …")}</p>
      </Panel>
    );
  }

  if (toolsErrored) {
    return (
      <Panel className="space-y-4 p-6">
        <p className="text-sm text-destructive">
          {t(
            "Could not load this department's existing tools, so it isn't safe to continue -- saving now could delete tools it already has.",
            "Die vorhandenen Tools dieser Abteilung konnten nicht geladen werden, daher ist ein Fortfahren nicht sicher -- ein Speichern jetzt könnte bereits vorhandene Tools löschen.",
          )}
        </p>
        {toolsError instanceof Error && (
          <p className="text-xs text-muted-foreground">{toolsError.message}</p>
        )}
        <button
          type="button"
          onClick={() => refetchTools()}
          className="w-full rounded-md border border-border px-4 py-2 text-sm font-medium text-foreground transition hover:bg-muted/40"
        >
          {t("Try again", "Erneut versuchen")}
        </button>
      </Panel>
    );
  }

  // The frame is keyed by the connection's NAME, not its database id -- so
  // `save` needs the resolved `connection`. If connections haven't loaded
  // yet, or `connectionId` matches nothing, block Continue entirely rather
  // than write the UUID (the very bug this guard exists to prevent) or an
  // empty-string key (worse).
  if (!connection) {
    return (
      <Panel className="space-y-4 p-6">
        <p className="text-sm text-destructive">
          {t(
            "Could not resolve this connection, so it isn't safe to continue -- saving now could write guardrails under the wrong key.",
            "Diese Verbindung konnte nicht aufgelöst werden, daher ist ein Fortfahren nicht sicher -- ein Speichern jetzt könnte Guardrails unter dem falschen Schlüssel speichern.",
          )}
        </p>
      </Panel>
    );
  }

  const save = async () => {
    const current = existing?.tools ?? {};
    const merged: Record<string, Record<string, unknown>> = {};
    for (const [key, raw] of Object.entries(current)) {
      merged[key] = assignment(raw, Boolean(raw?.enabled));
    }
    merged[connection.name] = assignment(current[connection.name], true);
    setSaving(true);
    try {
      await setTools.mutateAsync(merged);
      if (agent) {
        // The agent's rules as they stand (its department's), with the
        // basic setting picked here; published with the hire.
        const path = `/agents/${encodeURIComponent(agent.id)}/guardrails`;
        const rules = await api.get<AgentGuardrails>(path);
        const saved = await api.put<AgentGuardrails>(
          path,
          setForSave({ basic, rules: rules.rules }),
        );
        qc.setQueryData(guardrailKeys.agent(agent.id), saved);
        await publish.mutateAsync({
          agentId: agent.id,
          expectedCurrentVersionNo: agent.currentVersionNo ?? null,
        });
      }
      toast.success(t("Saved", "Gespeichert"));
      onDone();
    } catch (err) {
      toast.error(t("Could not save", "Konnte nicht gespeichert werden"), {
        description: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setSaving(false);
    }
  };

  return (
    <Panel className="space-y-4 p-6">
      <p className="text-sm text-muted-foreground">
        {agent
          ? t(
              `How far may your agent go on its own with ${connection.name} -- a change, a message it sends without asking first?`,
              `Wie weit darf dein Agent mit ${connection.name} selbstständig gehen -- eine Änderung, eine Nachricht, die er ohne Rückfrage verschickt?`,
            )
          : t(
              `${connection.name} is switched on for the department. What each agent may do there is set on the agent's page.`,
              `${connection.name} wird für die Abteilung eingeschaltet. Was ein Agent dort darf, legst du auf seiner Seite fest.`,
            )}
      </p>
      {agent && <BasicSettingTiles value={basic} onChange={setBasic} />}
      <button
        onClick={save}
        disabled={saving}
        className="w-full rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition hover:brightness-110 disabled:opacity-60"
      >
        {saving ? t("Saving…", "Wird gespeichert …") : t("Continue", "Weiter")}
      </button>
    </Panel>
  );
}

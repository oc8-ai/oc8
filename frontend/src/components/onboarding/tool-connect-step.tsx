import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { describeGuardrailSaveError } from "@/components/tool-guardrail-table";
import { SystemConnectDialog } from "@/components/systems/system-connect-dialog";
import { type GallerySystem, SystemGallery } from "@/components/systems/system-gallery";
import { api } from "@/lib/api";
import { type AgentDetail, toolNarrowing, useSetAgentNarrowing } from "@/lib/hooks-agent-detail";
import {
  type SystemConnectResult,
  type SystemEntry,
  firstAllowedScope,
  offeredEntry,
  useSystems,
} from "@/lib/systems";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";

/** The welcome wizard's "connect a tool" step: the same gallery and "System
 * verbinden" window as everywhere else, for the agent just created. One call
 * installs, enables, sets up, tests and binds the system; its MCP
 * `connectionId` goes to `onDone` so the Guardrails step can act on it. A
 * system without one hands on `null` -- callers treat that as "connected, but
 * skip Guardrails". Without any system the window can connect, `onSkip`.
 *
 * With an agent, the connected system is then turned on for it (the same
 * narrowing write as the agent's Tools tab, R16): the connect binds the login
 * but does not switch the tool on. Without an agent, "only this agent" is not
 * offered and the department is the default. */
export function ToolConnectStep({
  onDone,
  onSkip,
  agentId,
  departmentId,
}: {
  onDone: (connectionId: string | null) => void;
  onSkip: () => void;
  agentId?: string;
  departmentId?: string;
}) {
  const t = useT();
  const { lang } = useLang();
  const context = { agentId, departmentId };
  const catalogue = useSystems(context);
  const [target, setTarget] = useState<SystemEntry | null>(null);
  const qc = useQueryClient();
  const setNarrowing = useSetAgentNarrowing();

  const connected = async (result: SystemConnectResult) => {
    if (agentId) {
      try {
        // Fresh: the PUT replaces the whole narrowing.
        const agent = await qc.fetchQuery({
          queryKey: ["agents", agentId],
          queryFn: () => api.get<AgentDetail>(`/agents/${encodeURIComponent(agentId)}`),
          staleTime: 0,
        });
        await setNarrowing.mutateAsync({
          agentId,
          narrowing: { tools: toolNarrowing(agent, result.toolKey, true) },
        });
      } catch (error) {
        // The login and its binding stay; the agent's Tools tab turns it on.
        toast.error(describeGuardrailSaveError(error, t));
      }
    }
    onDone(result.connectionId);
  };

  const candidates = Array.isArray(catalogue.data)
    ? catalogue.data.filter((entry) => entry.connectVia === "window")
    : [];
  const settled = !catalogue.isLoading;

  // Calling `onSkip()` (which updates the wizard's own state) during render
  // would fire while this component is still rendering; an effect lets the
  // render finish first. `candidates.length` (a primitive) is the dependency
  // since the array is a fresh `.filter()` result every render.
  useEffect(() => {
    if (settled && candidates.length === 0) onSkip();
  }, [settled, candidates.length, onSkip]);

  if (!settled) {
    return (
      <Panel className="p-6 text-sm text-muted-foreground">
        {t("Loading available tools…", "Verfügbare Tools werden geladen …")}
      </Panel>
    );
  }
  // The effect above handles `onSkip()`; render nothing while it fires.
  if (candidates.length === 0) return null;

  const systems: GallerySystem[] = candidates.map((entry) => ({
    entry,
    key: entry.toolKey,
    label: entry.label,
    summary: resolveTranslation(entry.summary, entry.summaryTranslations, lang),
    category: entry.category,
    inUse: false,
    pending: false,
    muted:
      firstAllowedScope(offeredEntry(entry, context), "agent") === null
        ? t(
            "You may not connect this system here. Ask an administrator.",
            "Du darfst dieses System hier nicht verbinden. Frag eine Administratorin oder einen Administrator.",
          )
        : undefined,
  }));

  return (
    <Panel className="p-6">
      <SystemGallery
        systems={systems}
        onPick={(system) => system.entry && setTarget(system.entry)}
      />
      {target && (
        <SystemConnectDialog
          open
          onOpenChange={(open) => {
            if (!open) setTarget(null);
          }}
          system={target}
          context={context}
          defaultScope={agentId ? "agent" : "department"}
          hiring
          onConnected={(result) => void connected(result)}
        />
      )}
    </Panel>
  );
}

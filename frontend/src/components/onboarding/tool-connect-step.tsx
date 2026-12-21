import { useEffect, useState } from "react";
import { Panel } from "@/components/app-shell";
import { SystemConnectDialog } from "@/components/systems/system-connect-dialog";
import { type GallerySystem, SystemGallery } from "@/components/systems/system-gallery";
import { firstAllowedScope, type SystemEntry, useSystems } from "@/lib/systems";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";

/** The welcome wizard's "connect a tool" step: the same gallery and "System
 * verbinden" window as everywhere else, for the agent just created. One call
 * installs, enables, sets up, tests and binds the system; its MCP
 * `connectionId` goes to `onDone` so the Guardrails step can act on it. A
 * system without one hands on `null` -- callers treat that as "connected, but
 * skip Guardrails". Without any system the window can connect, `onSkip`. */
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
      firstAllowedScope(entry, "agent") === null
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
          defaultScope="agent"
          onConnected={(result) => onDone(result.connectionId)}
        />
      )}
    </Panel>
  );
}

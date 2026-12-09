// A shared department's connections: which its agents get (on/off) and the
// login they use when an agent has none of its own (`default_connection_id`).
// Nothing about what an agent may do there: a shared frame is dormant for
// guardrails (`PUT /departments/{id}/tools` refuses them,
// `guardrails_live_on_agents`), each agent's rules decide ("Was darf er?").
import { useMemo } from "react";
import { toast } from "sonner";
import { Switch } from "@/components/ui/switch";
import { describeGuardrailSaveError } from "@/components/tool-guardrail-table";
import { useCredentials, useMcpConnections, useMcpLogins } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

type FrameTools = Record<string, Record<string, unknown>>;

/** A frame entry as assignment only: on or off, all rights (the agent's
 *  rules narrow them), its default login kept. A dormant limit from before
 *  the rules is not sent again: the backend would refuse it. */
function assignmentEntry(
  raw: Record<string, unknown> | undefined,
  enabled: boolean,
): Record<string, unknown> {
  const login = raw?.default_connection_id;
  return {
    enabled,
    read: true,
    modify: true,
    default_connection_id: typeof login === "string" && login ? login : null,
  };
}

export function DepartmentConnectionsPanel({
  departmentId,
  tools,
  saveTools,
  saving,
}: {
  departmentId: string;
  tools: FrameTools;
  saveTools: (tools: FrameTools) => Promise<void>;
  saving: boolean;
}) {
  const t = useT();
  const { data: connections = [] } = useMcpConnections();
  const { data: logins = [] } = useMcpLogins();
  const { data: credentials = [] } = useCredentials();
  const credentialName = useMemo(
    () => new Map(credentials.map((c) => [c.id, c.name] as const)),
    [credentials],
  );
  // Every connection of the tenant, the department's own first.
  const keys = useMemo(() => {
    const named = Object.keys(tools);
    const others = connections.map((c) => c.name).filter((n) => !named.includes(n));
    return [...named, ...Array.from(new Set(others))];
  }, [tools, connections]);

  function save(key: string, enabled: boolean, login?: string | null) {
    const next: FrameTools = {};
    for (const k of new Set([...Object.keys(tools), key])) {
      const raw = tools[k];
      const entry = assignmentEntry(raw, k === key ? enabled : Boolean(raw?.enabled));
      if (k === key && login !== undefined) entry.default_connection_id = login;
      next[k] = entry;
    }
    saveTools(next).then(
      () => toast.success(t("Connections saved", "Verbindungen gespeichert"), { description: key }),
      (error: unknown) => toast.error(describeGuardrailSaveError(error, t)),
    );
  }

  return (
    <div>
      <div className="text-[10px] uppercase tracking-widest text-muted-foreground">
        {t("connections and logins", "Verbindungen und Zugänge")}
      </div>
      <h3 className="mt-0.5 font-serif text-lg">{t("Connections", "Verbindungen")}</h3>
      <p className="mt-1 text-sm text-muted-foreground">
        {t(
          "What an agent may do is set on the agent.",
          "Was ein Agent darf, legst du beim Agenten fest.",
        )}
      </p>
      {keys.length === 0 && (
        <p className="mt-3 rounded-md border border-dashed border-border/70 bg-background/30 p-4 text-center text-xs text-muted-foreground">
          {t("No connections yet.", "Noch keine Verbindungen.")}
        </p>
      )}
      <div className="mt-3 divide-y divide-border/60 rounded-md border border-border">
        {keys.map((key) => {
          const raw = tools[key];
          const on = Boolean(raw?.enabled);
          const own = logins.filter(
            (l) => l.name === key && (l.departmentId === null || l.departmentId === departmentId),
          );
          const current =
            typeof raw?.default_connection_id === "string" ? raw.default_connection_id : "";
          return (
            <div key={key} className="flex flex-wrap items-center gap-3 px-3 py-2.5">
              <Switch
                checked={on}
                disabled={saving}
                onCheckedChange={(next) => save(key, next)}
                aria-label={key}
              />
              <span className="min-w-0 flex-1 truncate text-sm font-medium">{key}</span>
              {on && own.length > 0 && (
                <select
                  aria-label={t("Default login for {tool}", "Standard-Zugang für {tool}").replace(
                    "{tool}",
                    key,
                  )}
                  value={current}
                  disabled={saving}
                  onChange={(e) => save(key, true, e.target.value || null)}
                  className="rounded-md border border-border bg-background/40 px-2 py-1 text-xs"
                >
                  <option value="">{t("No default login", "Kein Standard-Zugang")}</option>
                  {own.map((l) => (
                    <option key={l.id} value={l.id}>
                      {credentialName.get(l.credentialId) ?? l.id}
                    </option>
                  ))}
                </select>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}

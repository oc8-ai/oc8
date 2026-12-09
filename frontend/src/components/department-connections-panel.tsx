// A shared department's connections: which its agents get (on/off) and the
// login they use when an agent has none of its own (`default_connection_id`).
// Nothing about what an agent may do there: a shared frame is dormant for
// guardrails (`PUT /departments/{id}/tools` refuses new ones,
// `guardrails_live_on_agents`), each agent's rules decide ("Was darf er?").
// Old limits are kept unless removed on purpose (`lib/frame-entry.ts`).
import { useMemo, useState } from "react";
import { toast } from "sonner";
import { Switch } from "@/components/ui/switch";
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
import { hasLimits, keptEntry, withoutLimits, writableTools } from "@/lib/frame-entry";
import { describeGuardrailSaveError } from "@/components/tool-guardrail-table";
import { useCredentials, useMcpConnections, useMcpLogins } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

type FrameTools = Record<string, Record<string, unknown>>;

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

  const [confirmRemove, setConfirmRemove] = useState(false);
  const withLimits = Object.keys(tools).filter((k) => hasLimits(tools[k]));

  function write(next: FrameTools, description: string) {
    saveTools(next).then(
      () => toast.success(t("Connections saved", "Verbindungen gespeichert"), { description }),
      (error: unknown) => toast.error(describeGuardrailSaveError(error, t)),
    );
  }

  /** Switches `key` (or its default login); every other entry as stored. */
  function save(key: string, enabled: boolean, login?: string | null) {
    const next: FrameTools = writableTools(tools);
    next[key] = keptEntry(tools[key], enabled, login);
    write(next, key);
  }

  /** "Alte Grenzen entfernen": every entry without its old limits. */
  function removeLimits() {
    const next: FrameTools = {};
    for (const [k, raw] of Object.entries(tools))
      next[k] = withoutLimits(raw, Boolean(raw?.enabled));
    write(next, withLimits.join(", "));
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
      {withLimits.length > 0 && (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-3 rounded-md border border-border/70 bg-background/30 p-3 text-xs text-muted-foreground">
          <span>
            {t(
              "{tools} still carry old limits from before the rules. Agents with rules of their own don't use them; new agents start from them.",
              "{tools} tragen noch alte Grenzen aus der Zeit vor den Regeln. Agenten mit eigenen Regeln nutzen sie nicht; neue Agenten starten mit ihnen.",
            ).replace("{tools}", withLimits.join(", "))}
          </span>
          <button
            type="button"
            disabled={saving}
            onClick={() => setConfirmRemove(true)}
            className="rounded-md border border-border px-2.5 py-1 font-medium text-foreground transition hover:bg-accent disabled:opacity-60"
          >
            {t("Remove old limits", "Alte Grenzen entfernen")}
          </button>
        </div>
      )}
      <AlertDialog open={confirmRemove} onOpenChange={setConfirmRemove}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {t("Remove old limits?", "Alte Grenzen entfernen?")}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {t(
                "New agents, including ones hired from templates, will no longer get these limits, and agents still running without rules of their own lose them at once. Agents with their own rules keep them.",
                "Neue Agenten, auch aus Vorlagen, bekommen diese Grenzen dann nicht mehr, und Agenten, die noch ohne eigene Regeln laufen, verlieren sie sofort. Agenten mit eigenen Regeln behalten sie.",
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("Cancel", "Abbrechen")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                setConfirmRemove(false);
                removeLimits();
              }}
            >
              {t("Yes, remove them", "Ja, entfernen")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}

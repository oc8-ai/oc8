import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { Switch } from "@/components/ui/switch";
import { useT } from "@/lib/i18n";
import { useSetAgentWebSearch, type AgentDetail } from "@/lib/hooks-agent-detail";
import { useWebSearchAvailable } from "@/lib/web-search";

// An agent's own "Web search" switch (definition.web_search): on unless it
// was switched off, for every run of the agent -- a chat, a schedule, a
// trigger, a delegated task. The organisation's setting stays above it: with
// no search provider (or web search switched off there) no agent searches,
// so the switch then shows off and cannot be changed.
export function AgentWebSearchPanel({
  agent,
  mayManage,
}: {
  agent: Pick<AgentDetail, "id" | "webSearch">;
  mayManage: boolean;
}) {
  const t = useT();
  const save = useSetAgentWebSearch(agent.id);
  const available = useWebSearchAvailable();
  const enabled = agent.webSearch !== false;

  function onChange(next: boolean) {
    save.mutate(
      { enabled: next },
      {
        onSuccess: () =>
          toast.success(
            next
              ? t("Web search switched on", "Websuche eingeschaltet")
              : t("Web search switched off", "Websuche ausgeschaltet"),
            {
              description: t(
                "It takes effect when you publish this version.",
                "Sie wirkt, sobald du diese Version veröffentlichst.",
              ),
            },
          ),
        onError: (error) =>
          toast.error(t("Couldn't save web search", "Websuche nicht gespeichert"), {
            description: error instanceof Error ? error.message : String(error),
          }),
      },
    );
  }

  return (
    <Panel className="p-5">
      <div className="text-[10px] uppercase tracking-widest text-muted-foreground">
        {t("what it may look up outside", "was er außerhalb nachschlagen darf")}
      </div>
      <h3 className="mt-0.5 font-serif text-lg">{t("Web search", "Websuche")}</h3>
      <div className="mt-3 flex items-center gap-3">
        <Switch
          aria-label={t("Web search", "Websuche")}
          checked={available && enabled}
          disabled={!mayManage || !available || save.isPending}
          onCheckedChange={onChange}
        />
        <span className="text-sm">
          {t("May search the web on every run", "Darf bei jedem Lauf im Web suchen")}
        </span>
      </div>
      <p className="mt-2 text-xs text-muted-foreground">
        {t(
          "Searches go to the organisation's search provider; never used once a run holds restricted content.",
          "Suchanfragen gehen an den Suchanbieter der Organisation; nie genutzt, sobald ein Lauf eingeschränkte Inhalte enthält.",
        )}
      </p>
      {!available && (
        <p className="mt-2 text-xs text-amber-600 dark:text-amber-400">
          {t(
            "Your organisation has no web search set up, so no agent searches. An admin sets it up under Settings → Web search.",
            "Für eure Organisation ist keine Websuche eingerichtet, deshalb sucht kein Agent. Ein Admin richtet sie unter Einstellungen → Websuche ein.",
          )}
        </p>
      )}
      {mayManage && available && (
        <p className="mt-2 text-xs text-muted-foreground">
          {t(
            "Takes effect when you publish this version.",
            "Wirkt, sobald du diese Version veröffentlichst.",
          )}
        </p>
      )}
    </Panel>
  );
}

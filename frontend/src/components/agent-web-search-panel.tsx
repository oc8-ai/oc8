import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { ApplyBadge } from "@/components/apply-badge";
import { Switch } from "@/components/ui/switch";
import { useT } from "@/lib/i18n";
import { useSetAgentWebSearch, type AgentDetail } from "@/lib/hooks-agent-detail";
import { useWebSearchAvailability } from "@/lib/web-search";

// An agent's own "Web search" switch (definition.web_search): on unless it
// was switched off, for every run of the agent -- a chat, a schedule, a
// trigger, a delegated task. The organisation's setting stays above it: with
// no search provider (or web search switched off there) no agent searches,
// so the switch then shows off and cannot be changed. That is said only once
// the organisation's setting is known: while it is being asked the switch
// waits, and when it could not be read the switch stays usable.
export function AgentWebSearchPanel({
  agent,
  mayManage,
}: {
  agent: Pick<AgentDetail, "id" | "webSearch">;
  mayManage: boolean;
}) {
  const t = useT();
  const save = useSetAgentWebSearch(agent.id);
  const search = useWebSearchAvailability();
  // Known to be missing: asked, answered, and the answer was no.
  const unavailable = !search.available && !search.isLoading && !search.isError;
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
      <ApplyBadge when="publish" className="mt-1" />
      <div className="mt-3 flex items-center gap-3">
        <Switch
          aria-label={t("Web search", "Websuche")}
          checked={!unavailable && enabled}
          disabled={!mayManage || unavailable || search.isLoading || save.isPending}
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
      {search.isError && (
        <p className="mt-2 text-xs text-muted-foreground">
          {t(
            "Couldn't check whether your organisation has web search set up. The agent only searches when it has.",
            "Es ließ sich nicht prüfen, ob für eure Organisation eine Websuche eingerichtet ist. Der Agent sucht nur, wenn das der Fall ist.",
          )}
        </p>
      )}
      {unavailable && (
        <p className="mt-2 text-xs text-amber-600 dark:text-amber-400">
          {t(
            "Your organisation has no web search set up, so no agent searches. An admin sets it up under Settings → Web search.",
            "Für eure Organisation ist keine Websuche eingerichtet, deshalb sucht kein Agent. Ein Admin richtet sie unter Einstellungen → Websuche ein.",
          )}
        </p>
      )}
      {mayManage && !unavailable && (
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

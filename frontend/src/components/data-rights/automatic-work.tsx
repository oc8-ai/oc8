// What no decision about an agent reaches: its automatic runs, and what comes
// in through a webhook that does not say people write there.
import { Link } from "@tanstack/react-router";

import { fill } from "@/components/connections/texts";
import { Warning } from "@/components/data-rights/states";
import type { AgentDataRights, UnmarkedWebhook } from "@/lib/data-rights-api";
import { useT } from "@/lib/i18n";

/** The agent's webhooks without the switch, each with the way to it. Nothing
 *  when there is none. `newTab`: in a dialog, which leaving would close. */
export function UnmarkedWebhooks({
  agent,
  newTab = false,
}: {
  agent: AgentDataRights;
  newTab?: boolean;
}) {
  const t = useT();
  if (agent.webhooks.length === 0) return null;
  return (
    <Warning>
      <p>
        {fill(
          agent.reviewUntil !== null
            ? t(
                "Through these webhooks {agent} answers with everything it can reach, also after the decision.",
                "Über diese Webhooks antwortet {agent} auch nach der Entscheidung mit allem, was er erreicht.",
              )
            : t(
                "Through these webhooks {agent} answers with everything it can reach, whatever is released.",
                "Über diese Webhooks antwortet {agent} mit allem, was er erreicht, egal was freigegeben ist.",
              ),
          { agent: agent.name },
        )}{" "}
        {t(
          "If people write there, switch on “Messages from people arrive through this webhook”:",
          "Schreiben dort Personen, schalte „Über diesen Webhook kommen Nachrichten von Personen“ ein:",
        )}
      </p>
      <ul className="list-inside list-disc">
        {agent.webhooks.map((one) => (
          <li key={one.id}>
            <SwitchLink agentId={agent.id} webhook={one} newTab={newTab} />
          </li>
        ))}
      </ul>
    </Warning>
  );
}

function SwitchLink({
  agentId,
  webhook: { id, name, flow },
  newTab,
}: {
  agentId: string;
  webhook: UnmarkedWebhook;
  newTab: boolean;
}) {
  const t = useT();
  const props = {
    className: "underline underline-offset-2",
    ...(newTab ? { target: "_blank", rel: "noopener" } : {}),
  };
  if (flow === null)
    return (
      <Link
        to="/agents/$id"
        params={{ id: agentId }}
        search={{ tab: "config", trigger: id }}
        {...props}
      >
        {name
          ? fill(t("Webhook “{name}” of the agent", "Webhook „{name}“ des Agenten"), { name })
          : t("Webhook of the agent", "Webhook des Agenten")}
      </Link>
    );
  return (
    <Link to="/flows/$flowId/edit" params={{ flowId: flow.id }} {...props}>
      {name
        ? fill(t("Webhook “{name}” of the flow {flow}", "Webhook „{name}“ des Flows {flow}"), {
            name,
            flow: flow.name,
          })
        : fill(t("Webhook of the flow {flow}", "Webhook des Flows {flow}"), { flow: flow.name })}
    </Link>
  );
}

export function SchedulesGoOn() {
  const t = useT();
  return (
    <p>
      {t(
        "Schedules and other automatic runs go on as before.",
        "Zeitpläne und andere automatische Läufe gehen weiter wie bisher.",
      )}
    </p>
  );
}

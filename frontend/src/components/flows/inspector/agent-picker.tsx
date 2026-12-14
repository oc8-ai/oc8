// An agent or for-each stage's agent: a search box over the server's list of
// the agents this person may start (the first page by name), and the agents
// as cards with their avatar and department.

import { useState } from "react";

import { AgentAvatar } from "@/components/agent-avatar";
import { CardPicker } from "@/components/flows/inspector/card-picker";
import { FIELD, type Option } from "@/components/flows/inspector/fields";
import { useFlowStartableAgents } from "@/lib/flows";
import { useT } from "@/lib/i18n";
import { useDebouncedValue } from "@/lib/use-debounced-value";

/** How long the agent search waits for typing to settle before asking. */
const SEARCH_DEBOUNCE_MS = 250;

/** The chosen agent stays listed by name while a search no longer finds it. */
export function AgentPicker({
  agentId,
  agentName,
  departments,
  onChange,
}: {
  agentId: string;
  agentName: string;
  departments: Option[];
  onChange: (agentId: string, name: string) => void;
}) {
  const t = useT();
  const [search, setSearch] = useState("");
  const startable = useFlowStartableAgents(useDebouncedValue(search, SEARCH_DEBOUNCE_MS), true);
  const agents =
    agentId && !startable.agents.some((a) => a.id === agentId)
      ? [{ id: agentId, name: agentName || agentId }, ...startable.agents]
      : startable.agents;
  const departmentName = (id?: string) => departments.find((d) => d.id === id)?.name;
  return (
    <div className="grid gap-1.5">
      <input
        type="search"
        aria-label={t("Agent search", "Agentensuche")}
        value={search}
        onChange={(e) => setSearch(e.target.value)}
        placeholder={t("Search agents", "Agenten suchen")}
        className={FIELD}
      />
      <CardPicker
        label={t("Agent", "Agent")}
        value={agentId}
        onChange={(id, option) => onChange(id, option.name)}
        empty={
          startable.isLoading
            ? t("Loading…", "Lädt…")
            : t("No agent you may start matches.", "Kein Agent, den du starten darfst, passt.")
        }
        options={agents.map((a) => ({
          id: a.id,
          name: a.name,
          detail: "departmentId" in a ? departmentName(a.departmentId) : undefined,
          icon: <AgentAvatar seed={a.id} size={28} ariaHidden />,
        }))}
      />
    </div>
  );
}

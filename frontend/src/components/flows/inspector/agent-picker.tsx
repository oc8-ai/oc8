// An agent or for-each stage's agent: a search box over the server's list of
// the agents this person may start (the first page by name), and the choice.

import { useState } from "react";

import { FIELD } from "@/components/flows/inspector/fields";
import { useFlowStartableAgents } from "@/lib/flows";
import { useT } from "@/lib/i18n";
import { useDebouncedValue } from "@/lib/use-debounced-value";

/** How long the agent search waits for typing to settle before asking. */
const SEARCH_DEBOUNCE_MS = 250;

/** The chosen agent stays listed by name while a search no longer finds it. */
export function AgentPicker({
  agentId,
  agentName,
  onChange,
}: {
  agentId: string;
  agentName: string;
  onChange: (agentId: string, name: string) => void;
}) {
  const t = useT();
  const [search, setSearch] = useState("");
  const startable = useFlowStartableAgents(useDebouncedValue(search, SEARCH_DEBOUNCE_MS), true);
  const options =
    agentId && !startable.agents.some((a) => a.id === agentId)
      ? [{ id: agentId, name: agentName || agentId }, ...startable.agents]
      : startable.agents;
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
      <select
        aria-label={t("Agent", "Agent")}
        value={agentId}
        onChange={(e) =>
          onChange(e.target.value, options.find((a) => a.id === e.target.value)?.name ?? "")
        }
        className={FIELD}
      >
        <option value="">
          {startable.isLoading ? t("Loading…", "Lädt…") : t("Select…", "Auswählen…")}
        </option>
        {options.map((a) => (
          <option key={a.id} value={a.id}>
            {a.name}
          </option>
        ))}
      </select>
    </div>
  );
}

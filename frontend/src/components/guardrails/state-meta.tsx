// The state pill, a state's word for toggles and selects, and the "Gilt
// für" select.
import { TonePill } from "@/components/run-state-badge";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import type { RuleScope, State } from "@/lib/guardrail-rules";
import {
  STATE_COLOR,
  STATE_ICON,
  stateLabel,
  scopeKey,
  type ScopeChoice,
} from "@/components/guardrails/state-words";

/** A state as a pill; `muted` for one that only follows the basic setting. */
export function StatePill({ state, muted = false }: { state: State; muted?: boolean }) {
  const t = useT();
  return (
    <TonePill
      label={stateLabel(state, t)}
      color={STATE_COLOR[state]}
      className={cn("shrink-0", muted && "opacity-55")}
    />
  );
}

/** A state's icon and word, for toggle items and select items. */
export function StateWord({ state }: { state: State }) {
  const t = useT();
  const Icon = STATE_ICON[state];
  return (
    <span className="inline-flex items-center gap-1">
      <Icon className="h-3.5 w-3.5" style={{ color: STATE_COLOR[state] }} aria-hidden />
      {stateLabel(state, t)}
    </span>
  );
}

/** The "Gilt für" select. */
export function ScopeSelect({
  value,
  choices,
  onChange,
  className,
}: {
  value: RuleScope;
  choices: ScopeChoice[];
  onChange: (scope: RuleScope) => void;
  className?: string;
}) {
  const t = useT();
  const current = scopeKey(value);
  return (
    <Select
      value={current}
      onValueChange={(key) => {
        const found = choices.find((c) => c.key === key);
        if (found) onChange(found.scope);
      }}
    >
      <SelectTrigger
        aria-label={t("Applies to", "Gilt für")}
        className={cn("h-7 w-auto gap-1.5 px-2 text-xs", className)}
      >
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {choices.map((c) => (
          <SelectItem key={c.key} value={c.key} className="text-xs">
            {c.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

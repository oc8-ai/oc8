// A rule the agent's approvals suggest (`lib/guardrails-api.ts`): the
// banner under "Was darf er?" and its actions, which the approval card
// reuses (`compact`). Never applied by itself: accepting needs the click,
// an outward one also the tick. "Grenze ändern" (an "up to" only) takes any
// positive number, above the suggested one too.
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { ApiError } from "@/lib/api";
import {
  suggestionRefusal,
  useAcceptRuleSuggestion,
  useDeclineRuleSuggestion,
  type RuleSuggestion,
} from "@/lib/guardrails-api";
import { useLang, useT } from "@/lib/i18n";
import { describeRuleSaveError } from "@/lib/rule-save-error";
import {
  boundText as startingBound,
  parseBound,
  suggestionText,
} from "@/lib/rule-suggestion-words";

type T = (en: string, de: string) => string;

/** What became of the suggestion here: accepted (with the row as decided),
 *  declined, or no longer actionable (`gone`: stale, not open, learning
 *  switched off). */
export type SuggestionOutcome = "accepted" | "declined" | "gone";

/** Refusals after which the suggestion can no longer be taken: the list is
 *  fetched again, and the banner says why. */
const GONE = new Set(["stale", "not_open", "learning_off"]);

/** A refusal's code; the request's own validation (422 with a list: the
 *  bound out of range) reads as `bound_invalid`. */
function refusalCode(error: unknown): string | null {
  const code = suggestionRefusal(error);
  if (code !== null) return code;
  const detail =
    error instanceof ApiError ? (error.body as { detail?: unknown } | undefined)?.detail : null;
  return error instanceof ApiError && error.status === 422 && Array.isArray(detail)
    ? "bound_invalid"
    : null;
}

function refusalWords(error: unknown, t: T): string {
  switch (refusalCode(error)) {
    case "stale":
    case "not_open":
      return t("This suggestion is no longer current.", "Dieser Vorschlag ist nicht mehr aktuell.");
    case "rule_exists":
      return t(
        "Another rule now covers this action.",
        "Für diese Aktion gibt es inzwischen eine andere Regel.",
      );
    case "learning_off":
      return t(
        "Learning from approvals is switched off for this agent.",
        "Lernen aus Freigaben ist für diesen Agenten ausgeschaltet.",
      );
    case "bound_invalid":
      return t(
        "This limit does not work: enter a positive number that differs from the current rule.",
        "Diese Grenze geht nicht: Gib eine positive Zahl ein, die sich von der jetzigen Regel unterscheidet.",
      );
    case "bound_not_allowed":
      return t(
        "This suggestion has no limit to change.",
        "Bei diesem Vorschlag lässt sich keine Grenze ändern.",
      );
    case "outward_not_acknowledged":
      return t(
        "Confirm first that the agent then sends this outward without asking.",
        "Bestätige zuerst, dass der Agent das dann ohne Rückfrage nach außen schickt.",
      );
    case "not_converted":
    case "unreadable":
      return t(
        "This agent's rules cannot be changed this way right now. Set the rule by hand under “What may it do?”.",
        "Die Regeln dieses Agenten lassen sich gerade nicht so ändern. Lege die Regel von Hand unter „Was darf er?“ an.",
      );
  }
  if (error instanceof ApiError && error.status === 404) {
    return t(
      "You may not change this agent's rules.",
      "Du darfst die Regeln dieses Agenten nicht ändern.",
    );
  }
  // The rule an accept writes is no position in the person's list.
  return describeRuleSaveError(error, t, { withPosition: false });
}

/** "Übernehmen", "Grenze ändern" (an "up to" only) and "Nein, nicht
 *  vorschlagen", the outward tick, and the result in words (a live
 *  region; focus moves to the result). A declined suggestion is the
 *  caller's to remove and announce when it passes `onOutcome`. `blocked`
 *  says why accepting must wait (unsaved edits of the rules, which a save
 *  would overwrite). */
export function RuleSuggestionActions({
  agentId,
  suggestion,
  compact = false,
  blocked,
  onOutcome,
}: {
  agentId: string;
  suggestion: RuleSuggestion;
  compact?: boolean;
  blocked?: string;
  onOutcome?: (outcome: SuggestionOutcome, suggestion: RuleSuggestion) => void;
}) {
  const t = useT();
  const accept = useAcceptRuleSuggestion(agentId);
  const decline = useDeclineRuleSuggestion(agentId);
  const id = useId();
  const [ack, setAck] = useState(false);
  const [editing, setEditing] = useState(false);
  const [boundText, setBoundText] = useState(startingBound(suggestion.bound));
  const [result, setResult] = useState<{ text: string; done: boolean } | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const resultRef = useRef<HTMLParagraphElement>(null);

  useEffect(() => {
    if (editing) inputRef.current?.focus();
  }, [editing]);
  useEffect(() => {
    if (result?.done) resultRef.current?.focus();
  }, [result]);

  const outward = suggestion.tier === "outward";
  const mayChangeBound = suggestion.pattern === "up_to" && suggestion.bound !== null;
  const bound = editing ? parseBound(boundText) : undefined;
  const busy = accept.isPending || decline.isPending;
  const done = result?.done ?? false;
  const acceptDisabled = busy || Boolean(blocked) || (outward && !ack) || bound === "invalid";

  const refused = (error: unknown) => {
    const code = refusalCode(error);
    const gone = code !== null && GONE.has(code);
    setResult({ text: refusalWords(error, t), done: gone });
    if (gone) onOutcome?.("gone", suggestion);
  };

  const onAccept = () => {
    setResult(null);
    accept.mutate(
      {
        id: suggestion.id,
        bound: bound === undefined || bound === "invalid" ? undefined : bound,
        acknowledgeOutward: outward ? ack : undefined,
      },
      {
        onSuccess: (row) => {
          setResult({
            text:
              row.published === false
                ? t(
                    "Accepted – not published yet. The rule takes effect once this version is published.",
                    "Übernommen – noch nicht veröffentlicht. Die Regel gilt, sobald diese Version veröffentlicht ist.",
                  )
                : t("Accepted", "Übernommen"),
            done: true,
          });
          onOutcome?.("accepted", row);
        },
        onError: refused,
      },
    );
  };

  const onDecline = () => {
    setResult(null);
    decline.mutate(suggestion.id, {
      onSuccess: (row) => {
        if (onOutcome) {
          // The caller removes the suggestion and says so (and takes focus).
          setResult({ text: "", done: true });
          onOutcome("declined", row);
          return;
        }
        setResult({
          text: t(
            "Declined. It will not be suggested again.",
            "Abgelehnt. Das wird nicht wieder vorgeschlagen.",
          ),
          done: true,
        });
      },
      onError: refused,
    });
  };

  return (
    <div className={compact ? "mt-2 space-y-2" : "mt-3 space-y-3"}>
      {!done && outward && (
        <label htmlFor={`${id}-ack`} className="flex items-start gap-2 text-sm">
          <input
            id={`${id}-ack`}
            type="checkbox"
            checked={ack}
            onChange={(e) => setAck(e.target.checked)}
            className="mt-0.5 h-4 w-4 accent-[var(--primary)]"
          />
          <span>
            {t(
              "The agent then sends this outward without asking.",
              "Der Agent schickt das dann ohne Rückfrage nach außen.",
            )}
          </span>
        </label>
      )}
      {!done && editing && (
        <div className="space-y-1">
          <label htmlFor={`${id}-bound`} className="block text-xs font-medium">
            {t("New limit", "Neue Grenze")}
          </label>
          <input
            ref={inputRef}
            id={`${id}-bound`}
            type="number"
            inputMode="decimal"
            min="0"
            step="any"
            value={boundText}
            onChange={(e) => setBoundText(e.target.value)}
            aria-invalid={bound === "invalid"}
            aria-describedby={bound === "invalid" ? `${id}-bound-error` : undefined}
            className="w-40 rounded-md border border-input bg-background px-2 py-1 text-sm"
          />
          {bound === "invalid" && (
            <p id={`${id}-bound-error`} className="text-xs text-destructive">
              {t(
                "Enter a positive number (at most 28 digits before the decimal point).",
                "Gib eine positive Zahl ein (höchstens 28 Stellen vor dem Komma).",
              )}
            </p>
          )}
        </div>
      )}
      {!done && (
        <div className="flex flex-wrap items-center gap-2">
          <Button size="sm" onClick={onAccept} disabled={acceptDisabled}>
            {t("Accept", "Übernehmen")}
          </Button>
          {mayChangeBound && (
            <Button
              size="sm"
              variant="outline"
              onClick={() => setEditing((v) => !v)}
              disabled={busy}
              aria-expanded={editing}
            >
              {t("Change limit", "Grenze ändern")}
            </Button>
          )}
          <Button size="sm" variant="ghost" onClick={onDecline} disabled={busy}>
            {t("No, don't suggest", "Nein, nicht vorschlagen")}
          </Button>
        </div>
      )}
      {!done && blocked && <p className="text-xs text-muted-foreground">{blocked}</p>}
      <div role="status" aria-live="polite">
        {result?.text && (
          <p
            ref={resultRef}
            tabIndex={-1}
            className={
              result.done
                ? "text-sm font-medium outline-none"
                : "text-sm text-destructive outline-none"
            }
          >
            {result.text}
          </p>
        )}
      </div>
    </div>
  );
}

/** The banner: what the approvals were, what the rule would do, who
 *  approved, and its actions. */
export function RuleSuggestionBanner({
  agentId,
  suggestion,
  blocked,
  onOutcome,
}: {
  agentId: string;
  suggestion: RuleSuggestion;
  blocked?: string;
  onOutcome?: (outcome: SuggestionOutcome, suggestion: RuleSuggestion) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const headingId = useId();
  const words = suggestionText(suggestion, t, lang === "de" ? "de" : "en");
  return (
    <section
      aria-labelledby={headingId}
      className="rounded-lg border p-4 text-sm"
      style={{
        borderColor: "var(--status-warning)",
        background: "color-mix(in oklab, var(--status-warning) 8%, transparent)",
      }}
    >
      <p id={headingId} className="font-medium">
        {words.heading}
      </p>
      <p className="mt-1">{words.evidence}</p>
      <p className="mt-1 font-medium">{words.proposal}</p>
      {words.approvers && <p className="mt-1 text-xs text-muted-foreground">{words.approvers}</p>}
      <RuleSuggestionActions
        agentId={agentId}
        suggestion={suggestion}
        blocked={blocked}
        onOutcome={onOutcome}
      />
    </section>
  );
}

/** The suggestion on an approval card (chat, Live tab, inbox): its own
 *  labelled block below the decision, never part of it -- deciding the
 *  card creates no rule, only "Übernehmen" does. `onEngage` fires on the
 *  first click into it (see `useKeptSuggestion`). */
export function ApprovalRuleSuggestion({
  agentId,
  suggestion,
  onEngage,
  className,
}: {
  agentId: string;
  suggestion: RuleSuggestion;
  onEngage?: () => void;
  className?: string;
}) {
  const t = useT();
  const { lang } = useLang();
  const words = suggestionText(suggestion, t, lang === "de" ? "de" : "en");
  // The heading names the group for screen readers only; what is seen is
  // what was approved, then the proposal.
  return (
    <div
      role="group"
      aria-label={words.heading}
      onClickCapture={onEngage}
      className={`rounded-lg border border-border bg-background p-3 text-sm ${className ?? ""}`}
    >
      <p className="text-xs text-muted-foreground">
        <span aria-hidden="true">💡 </span>
        <span>{words.shortEvidence}</span>
      </p>
      <p className="mt-1 font-medium">{words.proposal}</p>
      {/* Keyed: a newer suggestion starts with fresh actions. */}
      <RuleSuggestionActions
        key={suggestion.id}
        agentId={agentId}
        suggestion={suggestion}
        compact
      />
    </div>
  );
}

// "Was darf er?" on the agent's page: its rules as `GET
// /agents/{id}/guardrails` returns them, edited in place and saved with
// `PUT` to the working copy. Like every other edit of the agent they take
// effect with "publish this version" (the publish bar above). Under the
// heading, for editors only, a banner per rule the agent's approvals
// suggest (`rule-suggestion.tsx`).
import { useMemo, useRef, useState } from "react";
import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { ApplyBadge } from "@/components/apply-badge";
import {
  RuleSuggestionBanner,
  type SuggestionOutcome,
} from "@/components/guardrails/rule-suggestion";
import { WasDarfErSection } from "@/components/guardrails/was-darf-er-section";
import {
  statusesOf,
  type GuardrailSet,
  type RuleDraft,
  type RuleScope,
} from "@/lib/guardrail-rules";
import {
  useAgentGuardrails,
  useInterpretRule,
  useRuleSuggestions,
  useSaveAgentGuardrails,
  type RuleSuggestion,
} from "@/lib/guardrails-api";
import { useT } from "@/lib/i18n";
import { describeRuleSaveError } from "@/lib/rule-save-error";

export function AgentRulesPanel({ agentId, mayManage }: { agentId: string; mayManage: boolean }) {
  const t = useT();
  const query = useAgentGuardrails(agentId);
  const save = useSaveAgentGuardrails(agentId);
  const interpret = useInterpretRule();
  // The person's unsaved edits; null while the page shows what is stored.
  const [draft, setDraft] = useState<GuardrailSet | null>(null);
  const data = query.data;
  const statuses = useMemo(() => statusesOf(data?.rules ?? []), [data]);
  const suggestions = useRuleSuggestions(agentId, mayManage && data?.mayEdit === true);
  // Suggestions decided here that the list no longer carries, kept so the
  // banner can say what became of them (accepted, no longer current).
  const [kept, setKept] = useState<Record<string, RuleSuggestion>>({});
  const [declined, setDeclined] = useState<string | null>(null);
  const suggestionsRef = useRef<HTMLDivElement>(null);
  const shown = useMemo(() => {
    const open = suggestions.data ?? [];
    const ids = new Set(open.map((s) => s.id));
    return [...open, ...Object.values(kept).filter((s) => !ids.has(s.id))].sort((a, b) =>
      a.createdAt.localeCompare(b.createdAt),
    );
  }, [suggestions.data, kept]);

  if (query.isLoading) {
    return (
      <Panel className="p-5 text-sm text-muted-foreground">
        {t("Loading the rules…", "Regeln werden geladen …")}
      </Panel>
    );
  }
  if (!data) {
    return (
      <Panel className="p-5 text-sm text-destructive">
        {t("The rules could not be loaded.", "Die Regeln konnten nicht geladen werden.")}
      </Panel>
    );
  }

  const stored: GuardrailSet = {
    schemaVersion: 1,
    basic: data.basic,
    rules: data.rules,
    ownActions: data.ownActions ?? [],
  };
  const value = draft ?? stored;
  const mayEdit = mayManage && data.mayEdit;
  const connections = data.actions.map((c) => c.connection);

  const onInterpret = (text: string, scopeHint?: RuleScope): Promise<RuleDraft | null> =>
    interpret.mutateAsync({ text, scopeHint, connections, target: { agentId } });

  const onOutcome = (outcome: SuggestionOutcome, s: RuleSuggestion) => {
    if (outcome === "declined") {
      setKept(({ [s.id]: _gone, ...rest }) => rest);
      setDeclined(
        t(
          "Suggestion declined. It will not be suggested again.",
          "Vorschlag abgelehnt. Er wird nicht wieder vorgeschlagen.",
        ),
      );
      suggestionsRef.current?.focus();
      return;
    }
    setDeclined(null);
    setKept((prev) => ({ ...prev, [s.id]: s }));
  };

  const banner = mayEdit ? (
    <div
      ref={suggestionsRef}
      tabIndex={-1}
      className={`space-y-3 outline-none ${shown.length > 0 || declined ? "mt-4" : ""}`}
    >
      {shown.map((s) => (
        <RuleSuggestionBanner
          key={s.id}
          agentId={agentId}
          suggestion={s}
          onOutcome={onOutcome}
          blocked={
            draft
              ? t(
                  "Save or discard your changes to the rules first.",
                  "Speichere oder verwirf zuerst deine Änderungen an den Regeln.",
                )
              : undefined
          }
        />
      ))}
      <div role="status" aria-live="polite" className="text-sm text-muted-foreground">
        {declined}
      </div>
    </div>
  ) : null;

  const onSave = () => {
    if (!draft) return;
    save.mutate(draft, {
      onSuccess: () => {
        setDraft(null);
        toast.success(t("Rules saved", "Regeln gespeichert"), {
          description: t(
            "They take effect once you publish this version.",
            "Sie gelten, sobald du diese Version veröffentlichst.",
          ),
        });
      },
      onError: (error) => toast.error(describeRuleSaveError(error, t)),
    });
  };

  return (
    <div className="space-y-3">
      <div className="flex justify-end">
        <ApplyBadge when="publish" />
      </div>
      <WasDarfErSection
        value={value}
        onChange={setDraft}
        catalog={data.actions}
        statuses={statuses}
        adminRows={data.adminRows}
        mode="edit"
        mayEdit={mayEdit}
        onInterpret={onInterpret}
        internalDomains={data.internalDomains}
        agentId={agentId}
        banner={banner}
      />
      {mayEdit && draft && (
        <Panel className="flex flex-wrap items-center justify-between gap-3 p-4">
          <span className="text-sm text-muted-foreground">
            {t(
              "Unsaved changes. Saved rules take effect once you publish this version.",
              "Ungespeicherte Änderungen. Gespeicherte Regeln gelten, sobald du diese Version veröffentlichst.",
            )}
          </span>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={() => setDraft(null)}
              disabled={save.isPending}
              className="rounded-md border border-border px-3 py-1.5 text-sm font-medium text-muted-foreground transition hover:bg-accent hover:text-foreground disabled:opacity-60"
            >
              {t("Discard", "Verwerfen")}
            </button>
            <button
              type="button"
              onClick={onSave}
              disabled={save.isPending}
              className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground transition hover:brightness-110 disabled:opacity-60"
            >
              {save.isPending
                ? t("Saving…", "Wird gespeichert…")
                : t("Save rules", "Regeln speichern")}
            </button>
          </div>
        </Panel>
      )}
    </div>
  );
}

import { useMemo, useRef, useState, type ReactNode } from "react";
import { Lock } from "lucide-react";
import { Panel } from "@/components/app-shell";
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
import { useLang, useT } from "@/lib/i18n";
import {
  currentStatus,
  draftFromInterpretation,
  euro,
  isOwnRowRule,
  isRowRule,
  isTextOnly,
  newRuleId,
  scopeWithin,
  withSelbststaendigSuggestions,
  type ActionEntry,
  type AdminRow,
  type ConnectionActions,
  type GuardrailRule,
  type GuardrailSet,
  type RuleDraft,
  type RuleScope,
  type RuleStatus,
  type OwnAction,
  type State,
} from "@/lib/guardrail-rules";
import { ActionList } from "@/components/guardrails/action-list";
import { BasicSettingTiles } from "@/components/guardrails/basic-setting-tiles";
import { RuleCard, type Proposal } from "@/components/guardrails/rule-card";
import { OwnActionDialog } from "@/components/guardrails/own-action-dialog";
import { RuleFreeText, type FocusRequest } from "@/components/guardrails/rule-free-text";
import { StatePill } from "@/components/guardrails/state-meta";
import { scopeLabel } from "@/components/guardrails/state-words";

type T = (en: string, de: string) => string;

/** The deleting and irreversible tiers: letting such an action run on its
 *  own needs the person's explicit confirmation (`risk_acknowledged`). */
const RISKY_TIERS = new Set(["destructive", "irreversible"]);

function lookup(catalog: readonly ConnectionActions[], scope: RuleScope): ActionEntry | undefined {
  if (!scope.connection || !scope.tool) return undefined;
  return catalog
    .find((c) => c.connection === scope.connection)
    ?.actions.find((a) => a.tool === scope.tool);
}

/** Whether `rule` lets a deleting or irreversible action run on its own
 *  without the person having confirmed it (`validate.check_against`). */
function needsRiskAck(rule: GuardrailRule, catalog: readonly ConnectionActions[]): boolean {
  if (rule.riskAcknowledged) return false;
  const action = lookup(catalog, rule.scope);
  if (!action || !RISKY_TIERS.has(action.tier)) return false;
  return rule.state === "auto" || rule.conditions.some((c) => c.then === "auto");
}

function isLocked(rule: GuardrailRule): boolean {
  return Boolean((rule as GuardrailRule & { locked?: boolean }).locked);
}

/** An admin row's note in words (`catalog.admin_rows`). */
function adminNote(note: string, t: T): string {
  const [code, arg = ""] = note.split(/:(.*)/s, 2);
  switch (code) {
    case "off":
      return t("Switched off", "Ausgeschaltet");
    case "no_read":
      return t("May not read", "Darf nicht lesen");
    case "no_change":
      return t("May not change anything", "Darf nichts ändern");
    case "only":
      return t("Only: {tools}", "Nur: {tools}").replace("{tools}", arg.split(",").join(", "));
    case "approval_from_eur": {
      const amount = Number(arg);
      return t("Approval from {amount}", "Freigabe ab {amount}").replace(
        "{amount}",
        Number.isFinite(amount) ? euro(amount, true) : arg,
      );
    }
    case "approval":
      return t("Always with approval", "Immer mit Freigabe");
    case "condition":
      return t("With approval under conditions", "Unter Bedingungen mit Freigabe");
    case "limit": {
      const [max, per] = arg.split("/");
      return per === "hour"
        ? t("At most {n} per hour", "Höchstens {n} pro Stunde").replace("{n}", max)
        : t("At most {n} per day", "Höchstens {n} pro Tag").replace("{n}", max);
    }
    default:
      return note;
  }
}

/** "Was darf er?": an agent's rules. The basic setting's tiles, one
 *  free-text field read at once in the browser, the rules as cards, every
 *  action of the agent's systems with its state, and the admin's locked
 *  rows. Controlled: every change goes through `onChange`; a save never
 *  waits for a check (`statuses` arrive later). With an agent (`agentId`)
 *  a rule can compare a field of the record and own actions can be created;
 *  before hire (the wizard) there is no agent to read with, so both say
 *  where to set them up. */
export function WasDarfErSection({
  value,
  onChange,
  catalog,
  statuses,
  adminRows,
  mode,
  mayEdit,
  onInterpret,
  internalDomains,
  agentId,
  banner,
}: {
  value: GuardrailSet;
  onChange: (next: GuardrailSet) => void;
  catalog: ConnectionActions[];
  statuses: Record<string, RuleStatus>;
  adminRows: AdminRow[];
  mode: "edit" | "compact" | "readonly";
  mayEdit: boolean;
  onInterpret: (text: string, scopeHint?: RuleScope) => Promise<RuleDraft | null>;
  internalDomains: string[];
  /** The agent being edited; none in the hire wizard. */
  agentId?: string;
  /** Shown directly under the heading (the rule suggestions). */
  banner?: ReactNode;
}) {
  const t = useT();
  const { lang } = useLang();
  const readonly = mode === "readonly" || !mayEdit;
  const [editing, setEditing] = useState<string | null>(null);
  const [interpreting, setInterpreting] = useState<ReadonlySet<string>>(new Set());
  const [proposals, setProposals] = useState<Record<string, RuleDraft | "not_understood">>({});
  const [confirm, setConfirm] = useState<{
    next: GuardrailSet;
    ruleId: string;
  } | null>(null);
  const [focus, setFocus] = useState<FocusRequest | null>(null);
  const [ownOpen, setOwnOpen] = useState(false);
  // The latest value, for answers that arrive after other changes.
  const latest = useRef(value);
  latest.current = value;

  const actionCount = useMemo(() => catalog.reduce((n, c) => n + c.actions.length, 0), [catalog]);

  /** Hands `next` on, unless `rule` now lets a deleting action run on its
   *  own: then only after the warning. */
  const commit = (next: GuardrailSet, rule?: GuardrailRule) => {
    if (rule && needsRiskAck(rule, catalog)) {
      setConfirm({ next, ruleId: rule.id });
      return;
    }
    onChange(next);
  };

  const replaceRule = (id: string, rule: GuardrailRule): GuardrailSet => ({
    ...latest.current,
    rules: latest.current.rules.map((r) => (r.id === id ? rule : r)),
  });

  const interpret = (rule: GuardrailRule) => {
    const id = rule.id;
    const hint = isEmptyScope(rule.scope) ? undefined : rule.scope;
    setInterpreting((prev) => new Set(prev).add(id));
    setProposals((prev) => {
      const next = { ...prev };
      delete next[id];
      return next;
    });
    onInterpret(rule.text ?? "", hint)
      .then((draft) => setProposals((prev) => ({ ...prev, [id]: draft ?? "not_understood" })))
      .catch(() => {
        /* no answer: the rule stays pending, the background tries again */
      })
      .finally(() =>
        setInterpreting((prev) => {
          const next = new Set(prev);
          next.delete(id);
          return next;
        }),
      );
  };

  const addText = (text: string, hint?: RuleScope) => {
    const rule: GuardrailRule = {
      id: newRuleId(),
      scope: hint ?? {},
      state: null,
      conditions: [],
      text,
      accepted: false,
      origin: "user",
    };
    onChange({ ...latest.current, rules: [...latest.current.rules, rule] });
    interpret(rule);
  };

  const addDraft = (draft: RuleDraft, accepted: boolean) => {
    const rule: GuardrailRule = { ...draft.rule, accepted };
    commit(
      { ...latest.current, rules: [...latest.current.rules, rule] },
      accepted ? rule : undefined,
    );
  };

  /** A new own action, and the row rule that gives it `state`. */
  const addOwnAction = (action: OwnAction, state: State) => {
    const current = latest.current;
    const own = current.ownActions ?? [];
    const row: GuardrailRule = {
      id: newRuleId(),
      scope: { connection: action.connection, tool: action.tool, ownAction: action.id },
      state,
      conditions: [],
      accepted: true,
      origin: "user",
    };
    commit(
      {
        ...current,
        ownActions: own.some((a) => a.id === action.id) ? own : [...own, action],
        rules: [...current.rules.filter((r) => !isOwnRowRule(r, action.id)), row],
      },
      row,
    );
  };

  const setRow = (connection: string, action: ActionEntry, state: State | null) => {
    const rules = latest.current.rules;
    const ownId = action.ownActionId;
    const existing = rules.find((r) =>
      ownId ? isOwnRowRule(r, ownId) : isRowRule(r, connection, action.tool),
    );
    if (state === null) {
      if (existing) onChange({ ...latest.current, rules: rules.filter((r) => r !== existing) });
      return;
    }
    const row: GuardrailRule = existing
      ? { ...existing, state, accepted: true, origin: "user" }
      : {
          id: newRuleId(),
          scope: ownId
            ? { connection, tool: action.tool, ownAction: ownId }
            : { connection, tool: action.tool },
          state,
          conditions: [],
          accepted: true,
          origin: "user",
        };
    commit(
      {
        ...latest.current,
        rules: existing ? rules.map((r) => (r === existing ? row : r)) : [...rules, row],
      },
      row,
    );
  };

  const proposalFor = (rule: GuardrailRule): Proposal | null => {
    if (!isTextOnly(rule)) return null;
    const local = proposals[rule.id];
    if (local === "not_understood") return { kind: "not_understood" };
    const draft =
      local ?? draftFromInterpretation(currentStatus(rule, statuses[rule.id])?.interpretation);
    if (!draft) return null;
    return {
      kind: "draft",
      draft,
      withinScope: scopeWithin(draft.rule.scope, rule.scope, catalog),
    };
  };

  return (
    <Panel className="p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="font-serif text-lg font-semibold">
            {t("What may it do?", "Was darf er?")}
          </h3>
          <p className="mt-1 text-sm text-muted-foreground">
            {t(
              "For everything that changes something, you decide: on its own, only with approval, or never. Reading is always allowed.",
              "Für alles, was etwas verändert, legst du fest: allein, nur mit Freigabe oder nie. Lesen ist immer erlaubt.",
            )}
          </p>
        </div>
        {catalog.length > 0 && (
          <span className="rounded-full border border-border px-2.5 py-0.5 text-[11px] text-muted-foreground">
            {(catalog.length === 1
              ? t("1 connection", "1 Verbindung")
              : t("{n} connections", "{n} Verbindungen").replace("{n}", String(catalog.length))) +
              " · " +
              (actionCount === 1
                ? t("1 action", "1 Aktion")
                : t("{n} actions", "{n} Aktionen").replace("{n}", String(actionCount)))}
          </span>
        )}
      </div>

      {banner}

      <div className="mt-5 space-y-5">
        <BasicSettingTiles
          value={value.basic}
          readonly={readonly}
          onChange={(basic) => {
            const next = { ...latest.current, basic };
            // Picking "Selbstständig" brings what the agent's connections
            // propose for it (e.g. email: free/busy only), as rules the
            // person keeps ("Übernehmen") or deletes.
            onChange(
              basic === "selbststaendig" && latest.current.basic !== "selbststaendig"
                ? withSelbststaendigSuggestions(next, catalog, (s) =>
                    lang === "de" ? s.reasonDe : s.reasonEn,
                  )
                : next,
            );
          }}
        />

        {!readonly && (
          <RuleFreeText
            catalog={catalog}
            internalDomains={internalDomains}
            focusRequest={focus}
            onAddDraft={addDraft}
            onAddText={addText}
          />
        )}

        {value.rules.length > 0 && (
          <div>
            <div className="mb-1.5 flex items-baseline justify-between gap-2">
              <span className="text-xs uppercase tracking-wider text-muted-foreground">
                {t("Rules", "Regeln")}
              </span>
              <span className="text-[11px] text-muted-foreground">
                {value.rules.length === 1
                  ? t("1 rule", "1 Regel")
                  : t("{n} rules", "{n} Regeln").replace("{n}", String(value.rules.length))}
              </span>
            </div>
            <div className="space-y-2">
              {value.rules.map((rule) => (
                <RuleCard
                  key={rule.id}
                  rule={rule}
                  status={currentStatus(rule, statuses[rule.id])}
                  locked={isLocked(rule)}
                  catalog={catalog}
                  agentId={agentId}
                  readonly={readonly}
                  editing={editing === rule.id}
                  interpreting={interpreting.has(rule.id)}
                  proposal={proposalFor(rule)}
                  onEdit={() => setEditing(rule.id)}
                  onReword={() => {
                    // Back into the free-text field, to say it differently.
                    onChange({
                      ...latest.current,
                      rules: latest.current.rules.filter((r) => r.id !== rule.id),
                    });
                    setFocus({ scope: rule.scope, text: rule.text ?? "", nonce: Date.now() });
                  }}
                  onCancelEdit={() => setEditing(null)}
                  onSave={(next) => {
                    setEditing(null);
                    const own: GuardrailRule = { ...next, origin: "user" };
                    commit(replaceRule(rule.id, own), own);
                  }}
                  onAccept={() => {
                    const next: GuardrailRule = { ...rule, accepted: true, origin: "user" };
                    commit(replaceRule(rule.id, next), next);
                  }}
                  onAcceptProposal={(draft) => {
                    const next: GuardrailRule = {
                      ...draft.rule,
                      id: rule.id,
                      text: rule.text,
                      understoodAs: draft.understoodAsDe,
                      accepted: true,
                      // The person's acceptance: theirs, and never with a
                      // risk acknowledgement they did not give.
                      origin: "user",
                      riskAcknowledged: false,
                    };
                    setProposals((prev) => {
                      const out = { ...prev };
                      delete out[rule.id];
                      return out;
                    });
                    commit(replaceRule(rule.id, next), next);
                  }}
                  onScopeChange={(scope) => {
                    const next: GuardrailRule = { ...rule, scope, origin: "user" };
                    commit(replaceRule(rule.id, next), next);
                    if (isTextOnly(rule)) interpret(next);
                  }}
                  onDelete={() =>
                    onChange({
                      ...latest.current,
                      rules: latest.current.rules.filter((r) => r.id !== rule.id),
                    })
                  }
                />
              ))}
            </div>
          </div>
        )}

        {mode !== "compact" && catalog.length > 0 && (
          <ActionList
            set={value}
            catalog={catalog}
            readonly={readonly}
            onSetRow={setRow}
            onDescribe={(scope) => setFocus({ scope, nonce: Date.now() })}
            onCreateOwnAction={agentId ? () => setOwnOpen(true) : undefined}
          />
        )}
        {agentId && !readonly && (
          <OwnActionDialog
            agentId={agentId}
            connections={catalog}
            open={ownOpen}
            onOpenChange={setOwnOpen}
            onAdd={addOwnAction}
          />
        )}

        {adminRows.length > 0 && (
          <div>
            <div className="mb-1.5 text-xs uppercase tracking-wider text-muted-foreground">
              {t("The admin's settings", "Vorgaben des Admins")}
            </div>
            <div className="overflow-hidden rounded-md border border-border/70">
              {adminRows.map((row, i) => (
                <div
                  key={`${row.connection}-${row.tool ?? ""}-${row.kind ?? ""}-${row.note}`}
                  data-testid={`admin-row-${i}`}
                  className="flex flex-wrap items-center justify-between gap-3 border-b border-border/60 px-3 py-2.5 last:border-b-0"
                >
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2 text-sm">
                      <Lock className="h-3.5 w-3.5 text-muted-foreground" aria-hidden />
                      <span className="font-medium">
                        {scopeLabel(
                          { connection: row.connection, tool: row.tool, kind: row.kind },
                          catalog,
                          t,
                        )}
                      </span>
                      <span className="text-xs text-muted-foreground">
                        {adminNote(row.note, t)}
                      </span>
                    </div>
                    <div className="mt-0.5 text-[11px] text-muted-foreground">
                      {t("Set by the admin", "Vom Admin festgelegt")}
                    </div>
                  </div>
                  <StatePill state={row.state} />
                </div>
              ))}
            </div>
          </div>
        )}
      </div>

      <AlertDialog open={confirm !== null} onOpenChange={(open) => !open && setConfirm(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("Without approval?", "Ohne Freigabe?")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t(
                "This action deletes or cannot be undone. Really without approval?",
                "Diese Aktion löscht oder ist nicht umkehrbar. Wirklich ohne Freigabe?",
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("Cancel", "Abbrechen")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                if (!confirm) return;
                onChange({
                  ...confirm.next,
                  rules: confirm.next.rules.map((r) =>
                    r.id === confirm.ruleId ? { ...r, riskAcknowledged: true } : r,
                  ),
                });
                setConfirm(null);
              }}
            >
              {t("Yes, without approval", "Ja, ohne Freigabe")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </Panel>
  );
}

function isEmptyScope(scope: RuleScope): boolean {
  return (
    scope.connection == null &&
    scope.tool == null &&
    scope.kind == null &&
    (scope.exceptTools ?? []).length === 0
  );
}

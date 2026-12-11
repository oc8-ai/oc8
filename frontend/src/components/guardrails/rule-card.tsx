import { Info, Loader2, Lock, Pencil, Trash2, TriangleAlert } from "lucide-react";
import { TonePill } from "@/components/run-state-badge";
import { useLang, useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { reasonWords } from "@/lib/guardrail-words";
import {
  draftHints,
  EXACT_ADDRESS_DENY,
  formatTestEvidence,
  isMoneyField,
  recordCheckPaths,
  isTextOnly,
  understoodAs,
  type ConnectionActions,
  type GuardrailRule,
  type RuleDraft,
  type RuleScope,
  type RuleStatus,
} from "@/lib/guardrail-rules";
import { CheckPaths } from "@/components/guardrails/check-paths";
import { RuleEditForm } from "@/components/guardrails/rule-edit-form";
import { ScopeSelect } from "@/components/guardrails/state-meta";
import { scopeChoices, scopeLabel } from "@/components/guardrails/state-words";

const OK = "var(--status-running)";
const WARN = "var(--status-warning)";

/** What the interpreter made of a text-only rule. */
export type Proposal =
  | { kind: "draft"; draft: RuleDraft; withinScope: boolean }
  | { kind: "not_understood" };

function Spinner({ label }: { label: string }) {
  return (
    <span
      role="status"
      className="inline-flex items-center gap-1.5 rounded-full border border-border px-2 py-0.5 text-[11px] text-muted-foreground"
    >
      <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
      <span aria-hidden>⏳</span>
      {label}
    </span>
  );
}

/** One rule: the person's words, what oc8 understood, where it applies, its
 *  check status -- and, in place, the structured form ("Bearbeiten"). */
export function RuleCard({
  rule,
  status,
  locked,
  catalog,
  agentId,
  readonly,
  editing,
  interpreting,
  proposal,
  onEdit,
  onReword,
  onCancelEdit,
  onSave,
  onAccept,
  onAcceptProposal,
  onScopeChange,
  onDelete,
}: {
  rule: GuardrailRule;
  /** Its status, only when it was computed for the rule as it is now. */
  status?: RuleStatus;
  locked: boolean;
  catalog: readonly ConnectionActions[];
  /** The agent being edited; none in the hire wizard. */
  agentId?: string;
  readonly: boolean;
  editing: boolean;
  interpreting: boolean;
  proposal: Proposal | null;
  onEdit: () => void;
  /** Put a text-only rule's words back into the free-text field. */
  onReword: () => void;
  onCancelEdit: () => void;
  onSave: (next: GuardrailRule) => void;
  onAccept: () => void;
  onAcceptProposal: (draft: RuleDraft) => void;
  onScopeChange: (scope: RuleScope) => void;
  onDelete: () => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const textOnly = isTextOnly(rule);
  const words = rule.text?.trim();
  const [de, en] = textOnly ? ["", ""] : understoodAs(rule, catalog);
  const understood = lang === "de" ? de : en;
  const system =
    catalog.find((c) => c.connection === rule.scope.connection)?.label ?? rule.scope.connection;
  const canEdit = !readonly && !locked;

  if (editing && canEdit && !textOnly) {
    return (
      <div
        data-testid={`rule-card-${rule.id}`}
        className="rounded-md border border-primary/50 bg-primary/5 p-3"
      >
        <div className="mb-3 flex items-start justify-between gap-3">
          <div className="text-sm">{words ? `„${words}“` : understood}</div>
          <span className="shrink-0 text-[10px] uppercase tracking-widest text-primary">
            {t("Editing", "Bearbeiten")}
          </span>
        </div>
        <RuleEditForm
          rule={rule}
          catalog={catalog}
          status={status}
          agentId={agentId}
          onDone={onSave}
          onCancel={onCancelEdit}
        />
      </div>
    );
  }

  const check = status?.check;
  const notUnderstood =
    proposal?.kind === "not_understood" || (textOnly && check === "uncheckable");
  const draft = proposal?.kind === "draft" ? proposal : null;
  const hints = draftHints(rule);

  let statusLine: React.ReactNode = null;
  if (textOnly) {
    if (notUnderstood) {
      statusLine = (
        <>
          <Uncheckable
            text={t(
              "could not be read → always with approval there",
              "konnte nicht übersetzt werden → dort immer mit Freigabe",
            )}
          />
          {canEdit && (
            <button
              type="button"
              onClick={onReword}
              className="text-xs text-primary hover:underline"
            >
              {t("change", "ändern")}
            </button>
          )}
        </>
      );
    } else if (!draft) {
      statusLine = (
        <>
          <Spinner label={t("being read …", "wird übersetzt …")} />
          {interpreting && (
            <span className="text-[11px] text-muted-foreground">
              {t("You can keep working.", "Du kannst weiterarbeiten.")}
            </span>
          )}
        </>
      );
    }
  } else if (check === "checkable") {
    const test = typeof status?.detail.test === "string" ? status.detail.test : "";
    const evidence = (status?.checkPath ?? []).map((e) => {
      const cond = rule.conditions[e.index];
      return {
        index: e.index,
        text: formatTestEvidence(
          e,
          lang === "de" ? "de" : "en",
          cond?.type ?? "text",
          cond ? isMoneyField(cond.field) : false,
        ),
      };
    });
    statusLine = (
      <>
        <TonePill label={`✅ ${t("checkable", "prüfbar")}`} color={OK} />
        {test && <span className="text-[11px] text-muted-foreground">{test}</span>}
        {evidence.map((line) => (
          <span key={line.index} className="text-[11px] text-muted-foreground">
            {line.text}
          </span>
        ))}
      </>
    );
  } else if (check === "uncheckable") {
    const why = reasonWords(status?.detail, t);
    statusLine = (
      <>
        <Uncheckable
          text={t(
            "not checkable → always with approval there",
            "nicht prüfbar → dort immer mit Freigabe",
          )}
        />
        {why && <span className="text-[11px] text-muted-foreground">{why}</span>}
        {canEdit && (
          <button type="button" onClick={onEdit} className="text-xs text-primary hover:underline">
            {t("change", "ändern")}
          </button>
        )}
      </>
    );
  } else {
    const why = reasonWords(status?.detail, t);
    statusLine = (
      <>
        <Spinner label={t("being checked …", "wird geprüft …")} />
        {why && <span className="text-[11px] text-muted-foreground">{why}</span>}
      </>
    );
  }
  const checkPaths = recordCheckPaths(rule, catalog);

  return (
    <div
      data-testid={`rule-card-${rule.id}`}
      className={cn(
        "rounded-md border border-border/70 bg-panel p-3",
        !rule.accepted && !textOnly && "border-dashed",
      )}
    >
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <div className="text-sm">{words ? `„${words}“` : understood}</div>
          {!textOnly && words && (
            <div className="mt-1.5 text-xs text-muted-foreground">{understood}</div>
          )}
          {draft && (
            <div className="mt-2 rounded-md border border-primary/40 bg-primary/5 p-2 text-xs">
              <div className="text-muted-foreground">
                {t("Understood as …", "Verstanden als …")}
              </div>
              <div className="mt-0.5">
                {lang === "de" ? draft.draft.understoodAsDe : draft.draft.understoodAsEn}
              </div>
              {draft.draft.hints.includes(EXACT_ADDRESS_DENY) && <AddressHint />}
              {!draft.withinScope ? (
                <div className="mt-1 text-[11px]" style={{ color: WARN }}>
                  {t(
                    "This goes beyond “Applies to” – please describe it more narrowly.",
                    "Das geht über „Gilt für“ hinaus – bitte genauer beschreiben.",
                  )}
                </div>
              ) : (
                canEdit && (
                  <button
                    type="button"
                    onClick={() => onAcceptProposal(draft.draft)}
                    className="mt-2 inline-flex items-center gap-1 rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground hover:brightness-110"
                  >
                    {t("Accept", "Übernehmen")}
                  </button>
                )
              )}
            </div>
          )}
          {hints.includes(EXACT_ADDRESS_DENY) && <AddressHint />}
          {checkPaths.length > 0 && (
            <div className="mt-1.5">
              <CheckPaths paths={checkPaths} />
            </div>
          )}
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <span className="shrink-0 text-[11px] uppercase tracking-wider text-muted-foreground">
              {t("Applies to", "Gilt für")}
            </span>
            {canEdit ? (
              <ScopeSelect
                value={rule.scope}
                choices={scopeChoices(rule.scope, catalog, t)}
                onChange={onScopeChange}
              />
            ) : (
              <span className="text-xs">{scopeLabel(rule.scope, catalog, t)}</span>
            )}
            {statusLine}
          </div>
          {textOnly && !notUnderstood && system && (
            <div className="mt-1.5 text-[11px] text-muted-foreground">
              {t(
                "Until it is settled, {system} needs approval for everything",
                "Bis es geklärt ist, braucht {system} für alles eine Freigabe",
              ).replace("{system}", system)}
            </div>
          )}
          {!rule.accepted && !textOnly && canEdit && (
            <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
              {t(
                "Not accepted yet – until then it counts strictly.",
                "Noch nicht übernommen – bis dahin gilt es streng.",
              )}
              <button
                type="button"
                onClick={onAccept}
                className="inline-flex items-center gap-1 rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground hover:brightness-110"
              >
                {t("Accept", "Übernehmen")}
              </button>
            </div>
          )}
          {locked && (
            <div className="mt-1.5 inline-flex items-center gap-1 text-[11px] text-muted-foreground">
              <Lock className="h-3 w-3" aria-hidden />
              {t("Set by the admin", "Vom Admin festgelegt")}
            </div>
          )}
        </div>
        {canEdit && (
          <div className="flex shrink-0 items-center gap-1">
            {!textOnly && (
              <button
                type="button"
                onClick={onEdit}
                className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-xs text-muted-foreground transition hover:bg-accent hover:text-foreground"
              >
                <Pencil className="h-3 w-3" aria-hidden />
                {t("Edit", "Bearbeiten")}
              </button>
            )}
            <button
              type="button"
              aria-label={t("Delete rule", "Regel löschen")}
              onClick={onDelete}
              className="rounded-md p-1.5 text-muted-foreground transition hover:bg-accent hover:text-foreground"
            >
              <Trash2 className="h-3.5 w-3.5" aria-hidden />
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

function Uncheckable({ text }: { text: string }) {
  return (
    <span
      className="inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px] font-medium"
      style={{
        color: WARN,
        borderColor: `color-mix(in oklab, ${WARN} 35%, transparent)`,
        background: `color-mix(in oklab, ${WARN} 10%, transparent)`,
      }}
    >
      <TriangleAlert className="h-3 w-3" aria-hidden />
      <span aria-hidden>⚠️</span>
      {text}
    </span>
  );
}

function AddressHint() {
  const t = useT();
  return (
    <div className="mt-1.5 flex items-start gap-1.5 text-[11px] text-muted-foreground">
      <Info className="mt-0.5 h-3 w-3 shrink-0" aria-hidden />
      {t(
        "This blocks only this exact address. More robust: block the whole domain, or allow only certain recipients.",
        "Das sperrt nur genau diese Adresse. Robuster ist es, eine ganze Domain zu sperren oder nur bestimmte Empfänger zu erlauben.",
      )}
    </div>
  );
}

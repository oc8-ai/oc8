// "Was darf er?" on the agent's page: its rules as `GET
// /agents/{id}/guardrails` returns them, edited in place and saved with
// `PUT` to the working copy. Like every other edit of the agent they take
// effect with "publish this version" (the publish bar above).
import { useMemo, useState } from "react";
import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { WasDarfErSection } from "@/components/guardrails/was-darf-er-section";
import { ApiError } from "@/lib/api";
import {
  statusesOf,
  type GuardrailSet,
  type RuleDraft,
  type RuleScope,
} from "@/lib/guardrail-rules";
import { useAgentGuardrails, useInterpretRule, useSaveAgentGuardrails } from "@/lib/guardrails-api";
import { useT } from "@/lib/i18n";

type T = (en: string, de: string) => string;

/** A refused save in words: the rule's position and why
 *  (`agents_write.refuse_rule`: `{error, index, detail}`). */
function describeRuleSaveError(error: unknown, t: T): string {
  if (error instanceof ApiError && error.status === 403) {
    return t(
      "You may not change this agent's rules.",
      "Du darfst die Regeln dieses Agenten nicht ändern.",
    );
  }
  const body = error instanceof ApiError ? (error.body as { detail?: unknown }) : null;
  const detail = body?.detail as { error?: unknown; index?: unknown } | undefined;
  if (detail && typeof detail.error === "string") {
    const which =
      typeof detail.index === "number"
        ? t("Rule {n}: ", "Regel {n}: ").replace("{n}", String(detail.index + 1))
        : "";
    switch (detail.error) {
      case "risk_not_acknowledged":
        return (
          which +
          t(
            "a deleting or irreversible action may only run on its own after you confirm it.",
            "eine löschende oder unumkehrbare Aktion darf nur nach deiner Bestätigung allein laufen.",
          )
        );
      case "unknown_connection":
      case "unknown_tool":
        return (
          which +
          t(
            "it names a system or action this agent does not have.",
            "sie nennt ein System oder eine Aktion, die dieser Agent nicht hat.",
          )
        );
      case "admin_rule_locked":
        return (
          which +
          t(
            "the admin's settings cannot be changed here.",
            "Vorgaben des Admins lassen sich hier nicht ändern.",
          )
        );
      case "invalid_rule":
        return (
          which +
          t(
            "it is incomplete or contradicts itself; change it or describe it differently.",
            "sie ist unvollständig oder widersprüchlich; ändere sie oder beschreibe sie anders.",
          )
        );
      default:
        return (
          which +
          t(
            "the server refused it. Check the rule and try again.",
            "der Server hat sie abgelehnt. Prüfe die Regel und versuche es erneut.",
          )
        );
    }
  }
  return error instanceof Error && error.message
    ? error.message
    : t("The rules could not be saved.", "Die Regeln konnten nicht gespeichert werden.");
}

export function AgentRulesPanel({ agentId, mayManage }: { agentId: string; mayManage: boolean }) {
  const t = useT();
  const query = useAgentGuardrails(agentId);
  const save = useSaveAgentGuardrails(agentId);
  const interpret = useInterpretRule();
  // The person's unsaved edits; null while the page shows what is stored.
  const [draft, setDraft] = useState<GuardrailSet | null>(null);
  const data = query.data;
  const statuses = useMemo(() => statusesOf(data?.rules ?? []), [data]);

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

// A tool call the agent's guardrail holds for a person, as a card in the turn
// that made it (the chat and the agent's Live tab) -- decided through the same
// approval endpoint as My work, under the same rules (`mayActOn`), so it
// disappears from there too. Core-neutral: it knows no capa. A call that
// carries a message (a body, a text) is shown as one -- recipients, subject,
// text -- whatever system it goes to; anything else as its arguments.
import { Check, Pencil, Send, ShieldQuestion, X } from "lucide-react";
import { useState } from "react";

import { isHttpUrl, RecordLink } from "@/components/dashboard/widgets/approvals-widget";
import { ConfirmApprove } from "@/components/approvals/confirm-approve";
import { SystemChangedNotice } from "@/components/connections/system-changed-notice";
import { ContentWithheld } from "@/components/data-rights/content-withheld";
import { ApprovalRuleSuggestion } from "@/components/guardrails/rule-suggestion";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { builderRefusalCode, builderRefusalText } from "@/lib/agent-builder-api";
import { ApiError } from "@/lib/api";
import { formatReasonContext, ruleLimitText } from "@/lib/approval-reason";
import { useKeptSuggestion } from "@/lib/guardrails-api";
import { useMay } from "@/lib/governance-hooks";
import { mayActOn, useApprovals, useDecideApproval, useStanding, type Approval } from "@/lib/hooks";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";

import { HeldFilePreview } from "./held-file-preview";

/** The arguments that carry a message's text, in the order looked for. */
const BODY_KEYS = ["body", "text", "message", "content", "body_text", "body_html", "comment"];
const SUBJECT_KEYS = ["subject", "title"];

export interface MessageShape {
  /** The arguments the text and the subject are in: the ones a person may
   *  edit before sending (the server allows nothing else). */
  bodyKey: string;
  subjectKey: string | null;
  subject: string | null;
  body: string;
  /** Every other argument with a value worth reading, as label and text. */
  fields: { key: string; value: string }[];
}

/** An argument as the person reads it. Every argument is shown whole --
 *  what is approved is the whole call, so nothing in it may be shortened:
 *  an empty value says so, a list of plain values is joined, anything else
 *  is its full JSON (a long one scrolls, it is never cut). */
export function argText(value: unknown): string {
  if (typeof value === "string") return value !== "" ? value : "—";
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (value === null || value === undefined) return "—";
  if (Array.isArray(value)) {
    if (value.length === 0) return "—";
    // Joined only while that cannot run two entries together.
    if (
      value.every((v) => typeof v === "number" || (typeof v === "string" && v && !v.includes(",")))
    )
      return value.join(", ");
  }
  return JSON.stringify(value);
}

/** The call as a message, when exactly one of its arguments is a text to
 *  send. Two texts would leave the person guessing which one goes out: the
 *  card then lists the arguments as they are. */
export function messageShape(args: Record<string, unknown>): MessageShape | null {
  const bodyKeys = BODY_KEYS.filter((k) => typeof args[k] === "string" && args[k]);
  if (bodyKeys.length !== 1) return null;
  const bodyKey = bodyKeys[0];
  const subjectKey = SUBJECT_KEYS.find((k) => typeof args[k] === "string" && args[k]);
  const fields = Object.entries(args)
    .filter(([k]) => k !== bodyKey && k !== subjectKey)
    .map(([key, v]) => ({ key, value: argText(v) }));
  return {
    bodyKey,
    subjectKey: subjectKey ?? null,
    subject: subjectKey ? String(args[subjectKey]) : null,
    body: String(args[bodyKey]),
    fields,
  };
}

/** `reply_all` -> "Reply all". */
function label(key: string): string {
  const words = key.replace(/[_-]+/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** The pending held calls this person may see: My work's list, polled while
 *  the turn's run is live. Without `approval:view` there is no list -- the
 *  call stays My work's alone, as with the chat's decisions. */
export function useHeldCallApprovals({ poll }: { poll: number | false }) {
  const may = useMay();
  const query = useApprovals("pending", {
    enabled: may("approval:view"),
    refetchInterval: poll,
  });
  return {
    data: query.data?.filter((a) => a.actionType === "tool_send" && !a.directAccess),
  };
}

export function HeldCallCard({ approval }: { approval: Approval }) {
  const t = useT();
  const { lang } = useLang();
  const standing = useStanding();
  const decide = useDecideApproval();
  const [decided, setDecided] = useState<"approved" | "rejected" | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  // Edit, then send: the text and subject as the person rewrites them. Sent
  // as the call's arguments; the server refuses any other change.
  const [draft, setDraft] = useState<{ subject: string; body: string } | null>(null);
  const [sentEdit, setSentEdit] = useState<Record<string, unknown> | null>(null);
  const withheld = !!approval.contentHidden;
  // Of a hidden card the server says who decides it all the same.
  const mayDecide = withheld
    ? !!approval.partWithheld
    : mayActOn(standing.seats, standing.decidesEverywhere, approval.departmentId ?? null);
  const blocked = approval.hiddenBecause === "blocked";
  const held = approval.toolArguments ?? {};
  const message = messageShape(held);
  // Once approved with an edit, the card shows what was actually approved.
  const editedArgs =
    sentEdit ??
    (approval.editedArguments && Object.keys(approval.editedArguments).length > 0
      ? approval.editedArguments
      : null);
  const args = editedArgs ?? held;
  const shown = editedArgs ? messageShape(editedArgs) : message;
  const status = decided ?? (approval.status === "pending" ? null : approval.status);
  // The rule suggestion the card's approvals reached (editors only; the
  // server decides). `approval` is the pending list's snapshot and never
  // refreshes, so once decided the card reads its row from that status's
  // list: the suggestion this very decision reached arrives there (the
  // live `agent.rule_suggestion` event refetches the approvals).
  const may = useMay();
  const decidedList = useApprovals(status ?? "pending", {
    enabled: status !== null && approval.agentId != null && may("approval:view"),
  });
  const decidedRow =
    status !== null ? decidedList.data?.find((a) => a.id === approval.id) : undefined;
  const liveSuggestion = decidedRow ? decidedRow.ruleSuggestion : approval.ruleSuggestion;
  const { suggestion, keep } = useKeptSuggestion(liveSuggestion);
  const title = resolveTranslation(approval.title, approval.titleTranslations, lang);
  // Why it waits: in words when the reason is known (an agent rule, a
  // condition), else the server's own detail.
  const why = [
    formatReasonContext(approval.reasonContext, t) ??
      resolveTranslation(approval.detail, approval.detailTranslations, lang),
    ruleLimitText(approval, t),
  ]
    .filter(Boolean)
    .join(" ");

  /** The held arguments with the draft's text, or undefined when the
   *  draft changes nothing (then it is a plain approval). */
  const editedArguments = (): Record<string, unknown> | undefined => {
    if (!draft || !message) return undefined;
    const next: Record<string, unknown> = { ...held, [message.bodyKey]: draft.body };
    if (message.subjectKey) next[message.subjectKey] = draft.subject;
    const changed =
      draft.body !== message.body ||
      (message.subjectKey !== null && draft.subject !== (message.subject ?? ""));
    return changed ? next : undefined;
  };

  const answer = (decision: "approve" | "reject") => {
    setProblem(null);
    const edited = decision === "approve" ? editedArguments() : undefined;
    decide.mutate(
      { approvalId: approval.id, decision, ...(edited ? { arguments: edited } : {}) },
      {
        onSuccess: () => {
          if (edited) setSentEdit(edited);
          setDraft(null);
          setDecided(decision === "approve" ? "approved" : "rejected");
        },
        onError: (error) => {
          const code = builderRefusalCode(error);
          setProblem(
            code
              ? builderRefusalText(code, null, t)
              : error instanceof ApiError && error.status === 422
                ? t(
                    "Only the text and the subject can be changed.",
                    "Nur Text und Betreff können geändert werden.",
                  )
                : error instanceof ApiError && error.status === 409
                  ? t("Someone else has decided already.", "Jemand anderes hat schon entschieden.")
                  : error instanceof ApiError && error.status === 403
                    ? t("You may not decide this.", "Du darfst das nicht entscheiden.")
                    : t(
                        "That did not work. Please try again.",
                        "Das hat nicht geklappt. Bitte versuch es erneut.",
                      ),
          );
        },
      },
    );
  };

  return (
    <section
      aria-label={withheld ? t("Allow this action?", "Diese Aktion erlauben?") : title}
      className="rounded-xl border border-status-warning/40 bg-status-warning/5 p-4 text-sm"
    >
      <div className="flex items-start gap-2">
        <ShieldQuestion className="mt-0.5 size-4 shrink-0 text-status-warning" aria-hidden />
        <div className="min-w-0 flex-1">
          <p className="font-medium">
            {message
              ? t("Send this message?", "Diese Nachricht senden?")
              : t("Allow this action?", "Diese Aktion erlauben?")}
          </p>
          <p className="text-xs text-muted-foreground">
            {approval.toolName ? (
              <code className="break-all font-mono">{approval.toolName}</code>
            ) : (
              title
            )}
            {why ? ` · ${why}` : ""}
          </p>
        </div>
      </div>

      {message && shown && draft ? (
        <div className="mt-3 space-y-2 rounded-lg border border-border bg-background p-3">
          {message.fields.length > 0 && (
            <dl className="space-y-0.5 text-xs">
              {message.fields.map((f) => (
                <div key={f.key} className="flex gap-2">
                  <dt className="w-24 shrink-0 text-muted-foreground">{label(f.key)}</dt>
                  <dd className="max-h-40 min-w-0 overflow-y-auto break-all">{f.value}</dd>
                </div>
              ))}
            </dl>
          )}
          {message.subjectKey && (
            <Input
              aria-label={t("Subject", "Betreff")}
              value={draft.subject}
              onChange={(e) => setDraft({ ...draft, subject: e.target.value })}
            />
          )}
          <Textarea
            aria-label={t("Message", "Nachricht")}
            rows={8}
            value={draft.body}
            onChange={(e) => setDraft({ ...draft, body: e.target.value })}
          />
        </div>
      ) : shown ? (
        <div className="mt-3 overflow-hidden rounded-lg border border-border bg-background">
          {(shown.fields.length > 0 || shown.subject) && (
            <dl className="space-y-0.5 border-b border-border px-3 py-2 text-xs">
              {shown.fields.map((f) => (
                <div key={f.key} className="flex gap-2">
                  <dt className="w-24 shrink-0 text-muted-foreground">{label(f.key)}</dt>
                  <dd className="max-h-40 min-w-0 overflow-y-auto break-all">{f.value}</dd>
                </div>
              ))}
              {shown.subject && (
                <div className="flex gap-2">
                  <dt className="w-24 shrink-0 text-muted-foreground">{t("Subject", "Betreff")}</dt>
                  <dd className="min-w-0 break-words font-medium">{shown.subject}</dd>
                </div>
              )}
            </dl>
          )}
          <p className="max-h-72 overflow-y-auto whitespace-pre-wrap px-3 py-2.5 text-sm [overflow-wrap:anywhere]">
            {shown.body}
          </p>
        </div>
      ) : (
        Object.keys(args).length > 0 && (
          <dl className="mt-3 space-y-0.5 rounded-lg border border-border bg-background px-3 py-2 text-xs">
            {Object.entries(args).map(([key, v]) => (
              <div key={key} className="flex gap-2">
                <dt className="w-24 shrink-0 text-muted-foreground">{label(key)}</dt>
                <dd className="max-h-40 min-w-0 overflow-y-auto break-all font-mono">
                  {argText(v)}
                </dd>
              </div>
            ))}
          </dl>
        )
      )}

      {withheld && (
        <ContentWithheld
          part={approval.partWithheld}
          because={approval.hiddenBecause}
          className="mt-3"
        />
      )}
      <HeldFilePreview approval={approval} />

      {isHttpUrl(approval.recordUrl) && (
        <RecordLink href={approval.recordUrl}>
          ↗ {t("Open the record", "Datensatz öffnen")}
        </RecordLink>
      )}

      <div className="mt-3 flex flex-wrap items-center gap-2">
        {status === null && mayDecide && (
          <>
            {!blocked && (
              <Button
                size="sm"
                disabled={decide.isPending}
                onClick={() => (approval.partWithheld ? setConfirming(true) : answer("approve"))}
              >
                {message ? <Send /> : <Check />}
                {message ? t("Send", "Senden") : t("Allow", "Erlauben")}
              </Button>
            )}
            {message && !draft && (
              <Button
                size="sm"
                variant="outline"
                disabled={decide.isPending}
                onClick={() => setDraft({ subject: message.subject ?? "", body: message.body })}
              >
                <Pencil />
                {t("Edit", "Bearbeiten")}
              </Button>
            )}
            {draft ? (
              <Button
                size="sm"
                variant="ghost"
                disabled={decide.isPending}
                onClick={() => setDraft(null)}
              >
                {t("Cancel", "Abbrechen")}
              </Button>
            ) : (
              <Button
                size="sm"
                variant="outline"
                disabled={decide.isPending}
                onClick={() => answer("reject")}
              >
                <X />
                {message ? t("Discard", "Verwerfen") : t("Reject", "Ablehnen")}
              </Button>
            )}
          </>
        )}
        {status === null && !mayDecide && (
          <p className="text-xs text-muted-foreground">
            {t("Waiting for an approver.", "Wartet auf eine Freigabe.")}
          </p>
        )}
        {status === "approved" && (decidedRow ?? approval).systemChanged && <SystemChangedNotice />}
        {status === "approved" && !(decidedRow ?? approval).systemChanged && (
          <p role="status" className="text-xs text-status-running">
            {message && editedArgs
              ? t(
                  "Approved with your changes — the agent sends this version now.",
                  "Mit deinen Änderungen freigegeben – der Agent sendet diese Fassung jetzt.",
                )
              : message
                ? t(
                    "Approved — the agent sends it now.",
                    "Freigegeben – der Agent sendet sie jetzt.",
                  )
                : t("Allowed — the agent carries on.", "Erlaubt – der Agent macht weiter.")}
          </p>
        )}
        {status === "rejected" && (
          <p role="status" className="text-xs text-muted-foreground">
            {message
              ? t("Discarded — nothing was sent.", "Verworfen – nichts wurde gesendet.")
              : t("Rejected.", "Abgelehnt.")}
          </p>
        )}
        {problem && (
          <p role="alert" className="text-xs text-destructive">
            {problem}
          </p>
        )}
      </div>

      <ConfirmApprove
        approval={approval}
        open={confirming}
        onOpenChange={setConfirming}
        onYes={() => answer("approve")}
      />

      {suggestion && approval.agentId && (
        <ApprovalRuleSuggestion
          agentId={approval.agentId}
          suggestion={suggestion}
          onEngage={keep}
          className="mt-3"
        />
      )}
    </section>
  );
}

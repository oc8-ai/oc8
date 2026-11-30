// A tool call the agent's guardrail holds for a person, as a card in the turn
// that made it (the chat and the agent's Live tab) -- decided through the same
// approval endpoint as My work, under the same rules (`mayActOn`), so it
// disappears from there too. Core-neutral: it knows no capa. A call that
// carries a message (a body, a text) is shown as one -- recipients, subject,
// text -- whatever system it goes to; anything else as its arguments.
import { Check, Send, ShieldQuestion, X } from "lucide-react";
import { useState } from "react";

import { isHttpUrl, RecordLink } from "@/components/dashboard/widgets/approvals-widget";
import { Button } from "@/components/ui/button";
import { ApiError } from "@/lib/api";
import { useMay } from "@/lib/governance-hooks";
import { mayActOn, useApprovals, useDecideApproval, useStanding, type Approval } from "@/lib/hooks";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";

/** The arguments that carry a message's text, in the order looked for. */
const BODY_KEYS = ["body", "text", "message", "content", "body_text", "body_html", "comment"];
const SUBJECT_KEYS = ["subject", "title"];
/** What a file attachment may hold besides its name and stay "a file". */
const FILE_KEYS = new Set([
  "filename",
  "name",
  "mimetype",
  "mime_type",
  "content_type",
  "size",
  "data",
  "datas",
  "content",
]);

export interface MessageShape {
  subject: string | null;
  body: string;
  /** Every other argument with a value worth reading, as label and text. */
  fields: { key: string; value: string }[];
}

/** "offer.pdf (application/pdf, 12 kB)" for an object that is clearly a
 *  file; null for anything else, which is then shown whole. */
function fileLabel(v: unknown): string | null {
  if (!v || typeof v !== "object" || Array.isArray(v)) return null;
  const o = v as Record<string, unknown>;
  if (!Object.keys(o).every((k) => FILE_KEYS.has(k))) return null;
  const type = o.mimetype ?? o.mime_type ?? o.content_type;
  if (o.filename === undefined && type === undefined) return null;
  if (o.filename !== undefined && o.name !== undefined && o.filename !== o.name) return null;
  const name = o.filename ?? o.name;
  if (typeof name !== "string" || !name) return null;
  const payload = o.data ?? o.datas ?? o.content;
  const bytes =
    typeof o.size === "number" ? o.size : typeof payload === "string" ? payload.length : null;
  const size =
    bytes === null ? null : bytes < 1024 ? `${bytes} B` : `${Math.round(bytes / 1024)} kB`;
  const extra = [typeof type === "string" ? type : null, size].filter(Boolean).join(", ");
  return extra ? `${name} (${extra})` : name;
}

/** An argument as the person reads it. Every argument is shown -- what is
 *  approved is the whole call, so nothing in it may be left out: an empty
 *  value says so, an attachment by its name, anything else as JSON. */
export function argText(value: unknown): string {
  if (typeof value === "string") return value.trim() ? value : "—";
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (value === null || value === undefined) return "—";
  if (Array.isArray(value)) {
    if (value.length === 0) return "—";
    if (value.every((v) => typeof v === "string" || typeof v === "number")) return value.join(", ");
    // A file by its name, type and size: only an object that is clearly
    // one (a filename or a type, nothing but file fields, no second name).
    // Anything else -- a recipient's address beside their name -- is whole.
    const files = value.map(fileLabel);
    if (files.every((f): f is string => f !== null)) return files.join(", ");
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
  const [problem, setProblem] = useState<string | null>(null);
  const mayDecide = mayActOn(
    standing.seats,
    standing.decidesEverywhere,
    approval.departmentId ?? null,
  );
  const args = approval.toolArguments ?? {};
  const message = messageShape(args);
  const status = decided ?? (approval.status === "pending" ? null : approval.status);
  const title = resolveTranslation(approval.title, approval.titleTranslations, lang);
  const why = resolveTranslation(approval.detail, approval.detailTranslations, lang);

  const answer = (decision: "approve" | "reject") => {
    setProblem(null);
    decide.mutate(
      { approvalId: approval.id, decision },
      {
        onSuccess: () => setDecided(decision === "approve" ? "approved" : "rejected"),
        onError: (error) =>
          setProblem(
            error instanceof ApiError && error.status === 409
              ? t("Someone else has decided already.", "Jemand anderes hat schon entschieden.")
              : error instanceof ApiError && error.status === 403
                ? t("You may not decide this.", "Du darfst das nicht entscheiden.")
                : t(
                    "That did not work. Please try again.",
                    "Das hat nicht geklappt. Bitte versuch es erneut.",
                  ),
          ),
      },
    );
  };

  return (
    <section
      aria-label={title}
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
            {approval.toolName ? <code className="font-mono">{approval.toolName}</code> : title}
            {why ? ` · ${why}` : ""}
          </p>
        </div>
      </div>

      {message ? (
        <div className="mt-3 overflow-hidden rounded-lg border border-border bg-background">
          {(message.fields.length > 0 || message.subject) && (
            <dl className="space-y-0.5 border-b border-border px-3 py-2 text-xs">
              {message.fields.map((f) => (
                <div key={f.key} className="flex gap-2">
                  <dt className="w-24 shrink-0 text-muted-foreground">{label(f.key)}</dt>
                  <dd className="min-w-0 break-words">{f.value}</dd>
                </div>
              ))}
              {message.subject && (
                <div className="flex gap-2">
                  <dt className="w-24 shrink-0 text-muted-foreground">{t("Subject", "Betreff")}</dt>
                  <dd className="min-w-0 break-words font-medium">{message.subject}</dd>
                </div>
              )}
            </dl>
          )}
          <p className="max-h-72 overflow-y-auto whitespace-pre-wrap px-3 py-2.5 text-sm">
            {message.body}
          </p>
        </div>
      ) : (
        Object.keys(args).length > 0 && (
          <dl className="mt-3 space-y-0.5 rounded-lg border border-border bg-background px-3 py-2 text-xs">
            {Object.entries(args).map(([key, v]) => (
              <div key={key} className="flex gap-2">
                <dt className="w-24 shrink-0 text-muted-foreground">{label(key)}</dt>
                <dd className="min-w-0 break-words font-mono">{argText(v)}</dd>
              </div>
            ))}
          </dl>
        )
      )}

      {isHttpUrl(approval.recordUrl) && (
        <RecordLink href={approval.recordUrl}>
          ↗ {t("Open the record", "Datensatz öffnen")}
        </RecordLink>
      )}

      <div className="mt-3 flex flex-wrap items-center gap-2">
        {status === null && mayDecide && (
          <>
            <Button size="sm" disabled={decide.isPending} onClick={() => answer("approve")}>
              {message ? <Send /> : <Check />}
              {message ? t("Send", "Senden") : t("Allow", "Erlauben")}
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={decide.isPending}
              onClick={() => answer("reject")}
            >
              <X />
              {message ? t("Discard", "Verwerfen") : t("Reject", "Ablehnen")}
            </Button>
          </>
        )}
        {status === null && !mayDecide && (
          <p className="text-xs text-muted-foreground">
            {t("Waiting for an approver.", "Wartet auf eine Freigabe.")}
          </p>
        )}
        {status === "approved" && (
          <p role="status" className="text-xs text-status-running">
            {message
              ? t("Approved — the agent sends it now.", "Freigegeben – der Agent sendet sie jetzt.")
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
    </section>
  );
}

// The Copilot's direct access in the chat (copilot direct access §3, §8): the
// offer and every held write as a card in the turn, and a banner while a grant
// is active. Decided through the chat's own door -- the person needs no seat.
import { ExternalLink, KeyRound, X } from "lucide-react";
import { useState } from "react";

import { HeldArguments } from "@/components/approvals/held-arguments";
import { ApprovedSystemChanged } from "@/components/connections/system-changed-notice";
import { ContentWithheld } from "@/components/data-rights/content-withheld";
import { isHttpUrl, RecordLink } from "@/components/approvals/record-link";
import { Button } from "@/components/ui/button";
import { scopedAlwaysAllow } from "@/lib/always-allow";
import { builderRefusalCode, builderRefusalText } from "@/lib/agent-builder-api";
import { ApiError } from "@/lib/api";
import {
  useDecideDirectAccess,
  useDirectAccessGrants,
  useMyDirectAccessApproval,
  useRevokeDirectAccess,
} from "@/lib/direct-access-api";
import type { Approval } from "@/lib/hooks";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import { oneVisibleLine, visibleText } from "@/lib/visible-text";

import { HeldFilePreview } from "./held-file-preview";
import { isPlainClick, objectHref } from "./object-links";
import { useObjectNavigation } from "./use-object-navigation";

type Chosen = NonNullable<NonNullable<Approval["directAccess"]>["chosenAgent"]>;

/** The backend's typed refusal (`detail: {code}`), if the error is one. */
function refusalCode(error: Error): string | null {
  if (!(error instanceof ApiError)) return null;
  const detail = (error.body as { detail?: { code?: unknown } } | undefined)?.detail;
  return typeof detail?.code === "string" ? detail.code : null;
}

/** When an access ends: within a day, so the weekday tells which one. */
function endText(iso: string, lang: string): string {
  return new Date(iso).toLocaleString(lang === "de" ? "de-DE" : "en-GB", {
    weekday: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** How it ended, in a word. */
function Outcome({ status }: { status: string }) {
  const t = useT();
  const words: Record<string, string> = {
    approved: t("Approved", "Zugestimmt"),
    rejected: t("Rejected", "Abgelehnt"),
    expired: t(
      "No longer open: it expired or was called off. Nothing was done.",
      "Nicht mehr offen: abgelaufen oder zurückgezogen. Es wurde nichts getan.",
    ),
    closed: t(
      "Approved by you. The department has decided, too.",
      "Von dir zugestimmt. Auch die Abteilung hat entschieden.",
    ),
  };
  return <span className="text-xs text-muted-foreground">{words[status] ?? ""}</span>;
}

/** What a held write would do, all of it: where, by which tool and login, and
 *  every value it sends. A web card has no login; its address or words are its
 *  values. */
function HeldCall({ approval, pending }: { approval: Approval; pending: boolean }) {
  const t = useT();
  const info = approval.directAccess;
  const edited = approval.editedArguments ?? {};
  // Once somebody changed them, those are what is sent.
  const args = Object.keys(edited).length > 0 ? edited : (approval.toolArguments ?? {});
  const where = approval.scope
    ? []
    : [
        [t("System", "System"), info?.label],
        [t("Tool", "Tool"), approval.toolName],
        [t("Login", "Login"), info?.loginName],
      ].filter(([, name]) => !!name);
  const heading = pending
    ? t("This will be sent", "Das wird gesendet")
    : t("What was asked for", "Darum ging es");
  return (
    <>
      {where.length > 0 && (
        <p data-testid="held-where" className="mt-2 text-xs [overflow-wrap:anywhere]">
          {where.map(([name, value], i) => (
            <span key={name}>
              {i > 0 && " · "}
              <span className="text-muted-foreground">{name}: </span>
              {oneVisibleLine(value ?? "")}
            </span>
          ))}
        </p>
      )}
      <section
        aria-label={heading}
        className="mt-2 rounded-lg border border-border bg-background px-3 py-2 text-xs"
      >
        <p className="mb-1 font-medium">{heading}</p>
        {Object.keys(args).length > 0 ? (
          <HeldArguments args={args} />
        ) : (
          <p className="text-muted-foreground">
            {t("The call has no values.", "Der Aufruf hat keine Werte.")}
          </p>
        )}
      </section>
      <HeldFilePreview approval={approval} />
    </>
  );
}

export function DirectAccessCard({
  approval: seen,
  onDecided,
}: {
  approval: Approval;
  /** The person decided it here. */
  onDecided?: (outcome: "approved" | "rejected") => void;
}) {
  const t = useT();
  const { lang } = useLang();
  // As it stands now: also once it was decided on a phone or in another window.
  const approval = useMyDirectAccessApproval(seen);
  const info = approval.directAccess;
  const decide = useDecideDirectAccess();
  const revoke = useRevokeDirectAccess(info?.sessionId ?? "");
  const { data: grants } = useDirectAccessGrants(info?.sessionId ?? null);
  const [decided, setDecided] = useState<"approved" | "rejected" | "awaiting" | null>(null);
  const [started, setStarted] = useState<Chosen | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [alwaysAllow, setAlwaysAllow] = useState(false);
  const openObject = useObjectNavigation();
  const [waited, setWaited] = useState(false);
  const awaitsDepartment = approval.status === "approved" && !!info?.awaitingDepartment;
  if (awaitsDepartment && !waited) setWaited(true);
  if (!info) return null;
  const agents = info.agents ?? [];
  const chosen = info.chosenAgent ?? started;
  const offersAgents = agents.length > 0 && !chosen;
  const isOffer = approval.actionType === "direct_access";
  // Person first, then the department (spec §1): the person's approval of a
  // write a department's policy holds leaves it waiting for that department.
  // Once the department has decided, too, only that is known here, not how.
  const status =
    approval.status === "pending"
      ? (decided ?? "pending")
      : awaitsDepartment
        ? "awaiting"
        : approval.status === "approved" && waited
          ? "closed"
          : approval.status;
  const grant = isOffer ? grants?.find((g) => g.approvalId === approval.id) : undefined;
  // Only the person's own pending write-tier card (the server says which):
  // never an offer, a department's card or a destructive/outward action.
  const offersAlwaysAllow =
    !!approval.alwaysAllowOffered &&
    !isOffer &&
    !offersAgents &&
    status === "pending" &&
    info.decider === "member";
  const scoped = offersAlwaysAllow ? scopedAlwaysAllow(approval, t) : null;
  const title = offersAgents
    ? t(`${agents[0].name} does this — run it?`, `${agents[0].name} erledigt das – starten?`)
    : oneVisibleLine(resolveTranslation(approval.title, approval.titleTranslations, lang));
  const account =
    info.account === "own"
      ? t("Using your own login", "Mit deinem eigenen Login")
      : info.account === "organisation"
        ? t("Using the organisation account", "Mit dem Organisationskonto")
        : t("The account could not be determined.", "Das Konto konnte nicht ermittelt werden.");
  // A refusal shown for an earlier answer must not stand next to a later
  // answer's outcome: cleared on every new answer and on its success.
  const answer = (decision: "approve" | "reject") => {
    setProblem(null);
    decide.mutate(
      {
        approvalId: approval.id,
        decision,
        ...(decision === "approve" && offersAlwaysAllow && alwaysAllow
          ? { alwaysAllow: true }
          : {}),
      },
      {
        onError: (error) => {
          const code = builderRefusalCode(error);
          setProblem(
            code === "direct_access_revoked" || code === "direct_access_blocked"
              ? builderRefusalText(code, null, t)
              : error.message,
          );
        },
        onSuccess: (dto) => {
          setProblem(null);
          setDecided(
            decision === "reject"
              ? "rejected"
              : dto?.directAccess?.awaitingDepartment
                ? "awaiting"
                : "approved",
          );
          onDecided?.(decision === "reject" ? "rejected" : "approved");
        },
      },
    );
  };

  const runAgent = (agent: { id: string; name: string }) => {
    setProblem(null);
    decide.mutate(
      { approvalId: approval.id, decision: "approve", agentId: agent.id },
      {
        onSuccess: (dto) => {
          setProblem(null);
          const next = dto?.directAccess?.chosenAgent;
          if (next) setStarted(next);
          else setDecided("approved");
          onDecided?.("approved");
        },
        onError: (error) =>
          setProblem(
            refusalCode(error) === "agent_not_runnable"
              ? t(
                  `You can no longer run ${agent.name}.`,
                  `Du darfst ${agent.name} nicht mehr starten.`,
                )
              : refusalCode(error)
                ? t(
                    "That did not work. Please try again.",
                    "Das hat nicht geklappt. Bitte versuch es erneut.",
                  )
                : error.message,
          ),
      },
    );
  };

  // A system it was worded from is blocked: nobody reads it for now, and the
  // person can only refuse it. The server refuses a yes, too.
  if (approval.contentHidden) {
    return (
      <div className="rounded-lg border border-border bg-card p-4 text-sm">
        <ContentWithheld part={approval.partWithheld} because={approval.hiddenBecause} />
        <div className="mt-3">
          {status === "pending" && info.decider === "member" ? (
            <Button
              size="sm"
              variant="outline"
              disabled={decide.isPending}
              onClick={() => answer("reject")}
            >
              {t("Reject", "Ablehnen")}
            </Button>
          ) : (
            <Outcome status={status} />
          )}
        </div>
        {problem && (
          <p role="alert" className="mt-2 text-xs text-destructive">
            {problem}
          </p>
        )}
      </div>
    );
  }

  if (chosen) {
    const href = objectHref("run", chosen.runId);
    return (
      <div className="rounded-lg border border-border bg-card p-4 text-sm">
        <div className="flex items-center gap-2 font-medium">
          <KeyRound className="size-4 text-primary" aria-hidden />
          <span>{title}</span>
        </div>
        <p className="mt-2">
          <a
            href={href ?? undefined}
            onClick={(e) => {
              if (!href || !openObject || !isPlainClick(e)) return;
              e.preventDefault();
              openObject(href);
            }}
            className="text-primary hover:underline"
          >
            {t(`${chosen.name} is on it.`, `${chosen.name} kümmert sich darum.`)}
          </a>
        </p>
      </div>
    );
  }

  return (
    <div className="rounded-lg border border-border bg-card p-4 text-sm">
      <div className="flex items-center gap-2 font-medium">
        <KeyRound className="size-4 text-primary" aria-hidden />
        <span>{title}</span>
      </div>
      {offersAgents && info.request && (
        <p className="mt-1 text-xs italic text-muted-foreground">
          {t("Hands over:", "Übergibt:")} “{visibleText(info.request)}”
        </p>
      )}
      {/* A web card (a host or a search) uses no account of the person's. */}
      {!approval.scope && <p className="mt-1 text-xs text-muted-foreground">{account}</p>}
      {approval.detail && !(offersAgents && approval.detail === info.request) && (
        <p className="mt-2 whitespace-pre-wrap [overflow-wrap:anywhere]">
          {visibleText(approval.detail)}
        </p>
      )}
      {isOffer && (
        <p className="mt-2 text-xs text-muted-foreground">
          {info.grantHours
            ? t(
                `Reading is allowed for ${info.grantHours} hours. Every change asks you again.`,
                `Lesen ist für ${info.grantHours} Stunden erlaubt. Jede Änderung fragt dich erneut.`,
              )
            : t(
                "Reading is allowed for the rest of this chat. Every change asks you again.",
                "Lesen ist für den Rest dieses Chats erlaubt. Jede Änderung fragt dich erneut.",
              )}
        </p>
      )}
      {!isOffer && !offersAgents && <HeldCall approval={approval} pending={status === "pending"} />}
      {isHttpUrl(approval.recordUrl) && (
        <RecordLink href={approval.recordUrl}>
          <ExternalLink className="h-3.5 w-3.5 shrink-0" aria-hidden />
          {t("Open the record", "Datensatz öffnen")}
        </RecordLink>
      )}
      {approval.relatedLinks
        ?.filter((link) => isHttpUrl(link.url))
        .map((link) => (
          <RecordLink key={link.url} href={link.url}>
            ↗ {link.label}
          </RecordLink>
        ))}
      {isHttpUrl(approval.resultUrl) && (
        <RecordLink href={approval.resultUrl}>
          <ExternalLink className="h-3.5 w-3.5 shrink-0" aria-hidden />
          {t("Created record", "Angelegter Datensatz")}
        </RecordLink>
      )}
      <div className="mt-3 flex flex-wrap items-center gap-2">
        {status === "pending" && info.decider === "member" && offersAgents && (
          <>
            <Button size="sm" disabled={decide.isPending} onClick={() => runAgent(agents[0])}>
              {t("Run agent", "Agent starten")}
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={decide.isPending}
              onClick={() => answer("approve")}
            >
              {t(
                `Do it myself with ${info.loginName || info.label}`,
                `Selbst machen mit ${info.loginName || info.label}`,
              )}
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={decide.isPending}
              onClick={() => answer("reject")}
            >
              {t("Reject", "Ablehnen")}
            </Button>
          </>
        )}
        {status === "pending" && info.decider === "member" && !offersAgents && (
          <>
            <Button size="sm" disabled={decide.isPending} onClick={() => answer("approve")}>
              {isOffer ? t("Allow", "Erlauben") : t("Approve", "Zustimmen")}
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={decide.isPending}
              onClick={() => answer("reject")}
            >
              {t("Reject", "Ablehnen")}
            </Button>
          </>
        )}
        {((status === "pending" && info.decider === "department") || status === "awaiting") && (
          <span className="text-xs text-muted-foreground">
            {t("Waiting for the department's approval.", "Wartet auf die Freigabe der Abteilung.")}
          </span>
        )}
        {status === "approved" && (
          <span className="text-xs text-muted-foreground">
            {grant?.expiresAt
              ? t(
                  `Approved until ${endText(grant.expiresAt, lang)}`,
                  `Erlaubt bis ${endText(grant.expiresAt, lang)}`,
                )
              : t("Approved", "Zugestimmt")}
          </span>
        )}
        {status === "approved" && !isOffer && <ApprovedSystemChanged approvalId={approval.id} />}
        {["rejected", "expired", "closed"].includes(status) && <Outcome status={status} />}
        {grant && (
          <Button
            size="sm"
            variant="ghost"
            disabled={revoke.isPending}
            onClick={() => revoke.mutate(grant.id)}
          >
            {t("Revoke access", "Zugriff entziehen")}
          </Button>
        )}
      </div>
      {offersAlwaysAllow && (
        <label className="mt-2 flex items-start gap-2 text-xs">
          <input
            type="checkbox"
            className="mt-0.5"
            checked={alwaysAllow}
            disabled={decide.isPending}
            onChange={(e) => setAlwaysAllow(e.target.checked)}
          />
          <span>
            <span className="font-medium">
              {scoped?.label ?? t("Always allow for me", "Immer erlauben (für mich)")}
            </span>
            <span className="block text-muted-foreground">
              {scoped?.help ??
                t(
                  "Only this tool on this connection, only for you, only actions that change data — never deleting or sending outside.",
                  "Nur dieses Werkzeug auf dieser Verbindung, nur für dich, nur ändernde Aktionen — nie Löschen oder Versenden nach außen.",
                )}
            </span>
          </span>
        </label>
      )}
      {offersAgents && agents.length > 1 && status === "pending" && info.decider === "member" && (
        <div className="mt-2 flex flex-wrap items-center gap-1 text-xs text-muted-foreground">
          <span>{t("Also fits: ", "Passt auch: ")}</span>
          {agents.slice(1).map((agent) => (
            <Button
              key={agent.id}
              size="sm"
              variant="ghost"
              className="h-6 px-2 text-xs"
              disabled={decide.isPending}
              aria-label={t(`Run ${agent.name}`, `${agent.name} starten`)}
              onClick={() => runAgent(agent)}
            >
              {agent.name}
            </Button>
          ))}
        </div>
      )}
      {problem && (
        <p role="alert" className="mt-2 text-xs text-destructive">
          {problem}
        </p>
      )}
    </div>
  );
}

/** "Direct access: Odoo (read) · Revoke" while a grant is active (§8). */
export function DirectAccessBanner({ sessionId }: { sessionId: string }) {
  const t = useT();
  const { lang } = useLang();
  const { data: grants } = useDirectAccessGrants(sessionId);
  const revoke = useRevokeDirectAccess(sessionId);
  if (!grants || grants.length === 0) return null;
  return (
    <div
      role="status"
      className="inline-flex min-h-9 flex-wrap items-center gap-2 rounded-full border border-border bg-card pl-3 pr-1 text-sm"
    >
      <KeyRound className="size-4 text-primary" aria-hidden />
      {grants.map((g) => (
        <span key={g.id} className="inline-flex items-center gap-1">
          {t("Direct access", "Direktzugriff")}: {g.label} (
          {g.expiresAt
            ? t(
                `read, until ${endText(g.expiresAt, lang)}`,
                `lesen, bis ${endText(g.expiresAt, lang)}`,
              )
            : t("read", "lesen")}
          ) ·
          <button
            type="button"
            onClick={() => revoke.mutate(g.id)}
            disabled={revoke.isPending}
            aria-label={`${t("Revoke", "Entfernen")} ${g.label}`}
            className="inline-flex items-center gap-1 rounded-full px-2 text-muted-foreground hover:bg-muted hover:text-foreground disabled:opacity-60"
          >
            {t("Revoke", "Entfernen")}
            <X className="size-3.5" aria-hidden />
          </button>
        </span>
      ))}
    </div>
  );
}

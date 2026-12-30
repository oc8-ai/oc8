// The Copilot Agent Builder's REST hooks: the "Agent anlegen" card and the
// agent ideas for the empty chat. Backend: api/v1/copilot_builder.py.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, ApiError, retryUnlessRefused } from "@/lib/api";
import { boardKeys } from "@/lib/boards-api";
import { describeSchedule } from "@/lib/describe-cron";
import type { Translate } from "@/lib/tool-labels";

export type BuilderStatus =
  | "draft"
  | "awaiting_approval"
  | "applied"
  | "rejected"
  | "expired"
  | "superseded";

export interface BuilderChoiceDTO {
  id: string;
  label: string;
}

export interface BuilderTriggerDTO {
  kind: string;
  cronExpression: string | null;
  /** The zone the schedule will run in (cron only); null reads as UTC. */
  timezone?: string | null;
  eventSource: string | null;
  eventType: string | null;
  taskText: string;
  /** A polled event's settings (`eventConfig`), with the event's labels. */
  settings?: BuilderTriggerSettingDTO[];
  /** "Only start if ...": checked on each event before its run starts. */
  precondition?: string | null;
}

export interface BuilderTriggerSettingDTO {
  key: string;
  label: string;
  labelTranslations: Record<string, string>;
  value: string;
}

/** One rule a Copilot proposal sets (`BuilderRuleDTO`): its status --
 *  "pending" ⏳, "checkable" ✅, "uncheckable" ⚠️ -- and what it was understood
 *  as, worded from the rule itself. */
export interface BuilderRuleDTO {
  id: string;
  connection: string | null;
  tool: string | null;
  kind: string | null;
  state: string | null;
  text: string | null;
  understoodAs: { de: string; en: string } | null;
  check: "pending" | "checkable" | "uncheckable";
  reason: string | null;
  /** "Ersetzt": the rule of the same id it replaces, as it reads today. */
  replaces?: { text: string | null; understoodAs: { de: string; en: string } | null } | null;
  /** oc8's "changes stay off" `never` on its system outranks it. */
  overridden?: boolean;
  /** The own action it is scoped to (its id), when it is. */
  ownAction?: string | null;
  /** How oc8 checks each record condition: the read tool and the whole
   *  field it compares -- never a value of the record. */
  checkPaths?: BuilderCheckPathDTO[];
  /** Why it is not ✅ yet, in plain words. */
  reasonWords?: { de: string; en: string } | null;
}

/** How a proposed record condition is checked (`BuilderCheckPathDTO`). */
export interface BuilderCheckPathDTO {
  readTool: string;
  readToolLabel: string;
  field: string;
}

/** An own action a Copilot proposal adds (`BuilderOwnActionDTO`): the one
 *  exact call it is recognised by, and its check. */
export interface BuilderOwnActionDTO {
  id: string;
  label: string;
  connection: string;
  tool: string;
  match: Record<string, unknown>;
  check: "pending" | "checkable" | "uncheckable";
  reason: string | null;
  reasonWords?: { de: string; en: string } | null;
  understoodAs?: { de: string; en: string } | null;
}

export interface BuilderDatasetDTO {
  key: string;
  label: string;
  grain: string;
  fieldCount: number;
  /** Empty for a reader who does not get the words of the proposal. */
  fields?: { key: string; label: string; type: string; currency: string | null }[];
}

/** One block of a proposed dashboard: what it shows, as "dataset.field". */
export interface BuilderBlockDTO {
  type: string;
  title: string | null;
  shows: string[];
  artifactRef: string | null;
}

/** The dashboard a proposal creates or changes. */
export interface BuilderBoardDTO {
  /** The board changed, or once applied the board created; null before. */
  boardId: string | null;
  mode: "create" | "update";
  title: string;
  /** Null where a change leaves it as it is. */
  description?: string | null;
  datasets: BuilderDatasetDTO[];
  blockCount: number;
  blocks?: BuilderBlockDTO[];
  /** The earlier version a change brings back. */
  restoresVersion?: number | null;
}

export interface AgentBuilderDTO {
  id: string;
  /** "blocked": an administrator blocks a system it was worded from. Nothing of it is here. */
  hiddenBecause?: "blocked" | null;
  /** What is shown: sent back with "Send for approval". */
  revision: number;
  status: BuilderStatus;
  sessionId: string | null;
  /** Null while the agent goes into a department the proposal creates. */
  departmentId: string | null;
  departmentName: string;
  /** The proposal creates `departmentName` for its agent. */
  newDepartment: boolean;
  /** Of the department it creates. */
  departmentGoal?: string;
  departmentIcon?: string;
  name: string;
  roleTitle: string;
  mission: string;
  /** Missions the same proposal sets before that one. */
  earlierMissions?: string[];
  model: BuilderChoiceDTO | null;
  skills: BuilderChoiceDTO[];
  triggers: BuilderTriggerDTO[];
  systems: string[];
  /** What else limits what the agent may use. */
  narrowed?: { key: string; value: string }[];
  /** The agent's basic setting, when the proposal sets one. */
  basic?: string | null;
  rules: BuilderRuleDTO[];
  /** "Wird entfernt": every rule the proposal removes, as it reads today. */
  removedRules?: BuilderRuleDTO[];
  /** The own actions the proposal adds, each with its check. */
  ownActions?: BuilderOwnActionDTO[];
  expiresAt: string | null;
  mayCreate: boolean;
  mayRequest: boolean;
  readOnly: boolean;
  refusal: string | null;
  failedStep: number | null;
  /** Why that step failed (a fixed code), when the server said. */
  failedReason: string | null;
  rejectedReason: string | null;
  agent: { id: string; name: string; status: string } | null;
  /** "board" for a dashboard-only proposal: no new agent, so `name`,
   *  `roleTitle` and `mission` are empty. */
  kind: "agent" | "board";
  board: BuilderBoardDTO | null;
  /** The others, where the proposal has more than one. */
  moreBoards?: BuilderBoardDTO[];
  /** Fixed codes for what was left out on apply, e.g. "trigger_needs_login". */
  notices?: string[];
}

/** When a proposed trigger makes the agent work, in plain words. */
export function builderTriggerWhenText(trigger: BuilderTriggerDTO, t: Translate): string {
  if (trigger.kind === "cron" && trigger.cronExpression) {
    // The zone the schedule will run in: the one proposed, else the
    // organisation's (the server fills it in); none reads as UTC.
    return describeSchedule(trigger.cronExpression, trigger.timezone, t);
  }
  if (trigger.kind === "event") {
    return t(
      `When ${trigger.eventSource ?? ""} reports ${trigger.eventType ?? ""}`,
      `Wenn ${trigger.eventSource ?? ""} ${trigger.eventType ?? ""} meldet`,
    );
  }
  return t("On demand", "Auf Abruf");
}

/** What a notice on an applied card asks of the person; null for an unknown code. */
export function builderNoticeText(code: string, t: Translate): string | null {
  switch (code) {
    case "trigger_needs_login":
      return t(
        "The agent was created without its email trigger: pick its mailbox in the agent's tool settings, then add the trigger on the agent's page.",
        "Der Agent wurde ohne seinen E-Mail-Auslöser angelegt: Wähl sein Postfach in den Tool-Einstellungen des Agenten und leg den Auslöser dann auf der Seite des Agenten an.",
      );
    default:
      return null;
  }
}

export interface LocalizedText {
  en: string;
  de: string;
}

export interface AgentIdeaDTO {
  key: string;
  title: LocalizedText;
  subtitle: LocalizedText;
  prompt: LocalizedText;
}

export const builderKeys = {
  one: (proposalId: string) => ["copilot", "builder", proposalId] as const,
  ideas: ["copilot", "agent-ideas"] as const,
};

export function useAgentBuilder(proposalId: string | null) {
  return useQuery({
    queryKey: builderKeys.one(proposalId ?? ""),
    queryFn: () =>
      api.get<AgentBuilderDTO>(`/copilot/builder/${encodeURIComponent(proposalId ?? "")}`),
    enabled: !!proposalId,
    retry: retryUnlessRefused,
  });
}

function useBuilderAction(proposalId: string, action: "apply" | "request") {
  const qc = useQueryClient();
  return useMutation({
    // `revision`: what the person has before them. A colleague is sent that and nothing else.
    mutationFn: (revision?: number) =>
      api.post<AgentBuilderDTO>(
        `/copilot/builder/${encodeURIComponent(proposalId)}/${action}`,
        revision === undefined ? {} : { revision },
      ),
    onSuccess: (dto) => {
      qc.setQueryData(builderKeys.one(proposalId), dto);
      // An applied proposal created or changed a dashboard: read it and the
      // board lists again, so open tiles and lists show what just landed.
      const boardId = dto.status === "applied" ? dto.board?.boardId : null;
      if (boardId) {
        void qc.invalidateQueries({ queryKey: boardKeys.one(boardId) });
        void qc.invalidateQueries({ predicate: (q) => q.meta?.boardList === true });
      }
    },
    // A refusal is stored on the proposal; read it back.
    onError: () => qc.invalidateQueries({ queryKey: builderKeys.one(proposalId) }),
  });
}

export function useApplyAgentBuilder(proposalId: string) {
  return useBuilderAction(proposalId, "apply");
}

export function useRequestAgentBuilder(proposalId: string) {
  return useBuilderAction(proposalId, "request");
}

export function useAgentIdeas(enabled: boolean) {
  return useQuery({
    queryKey: builderKeys.ideas,
    queryFn: () => api.get<AgentIdeaDTO[]>("/copilot/agent-ideas"),
    enabled,
    staleTime: 60_000,
  });
}

/** The code of an `agent_builder:<code>` refusal, or null for anything else. */
export function builderRefusalCode(error: unknown): string | null {
  if (error instanceof ApiError && error.message.startsWith("agent_builder:")) {
    return error.message.slice("agent_builder:".length);
  }
  return null;
}

/** Why a dashboard proposal was refused (`builder_tools._REFUSALS`,
 *  `builder_notice.REASONS`); null for a code that is not about dashboards. */
function boardReasonText(code: string, t: Translate): string | null {
  switch (code) {
    case "department_changed":
      return t(
        "The dashboard moved to another department meanwhile. Reject this request so it can be requested again.",
        "Das Dashboard ist inzwischen in eine andere Abteilung gewechselt. Lehne diese Anfrage ab, damit sie neu angefragt werden kann.",
      );
    case "board_unknown":
      return t(
        "This dashboard no longer exists or is out of reach.",
        "Dieses Dashboard gibt es nicht mehr oder es ist nicht erreichbar.",
      );
    case "agent_unknown":
      return t(
        "The agent that should fill the dashboard no longer exists or is out of reach.",
        "Der Agent, der das Dashboard füllen soll, existiert nicht mehr oder ist nicht erreichbar.",
      );
    case "agent_other_department":
      return t(
        "A dashboard can only go to an agent of its own department.",
        "Ein Dashboard kann nur an einen Agenten seiner eigenen Abteilung gehen.",
      );
    case "board_version_unknown":
      return t(
        "That earlier version of the dashboard does not exist.",
        "Diese frühere Version des Dashboards gibt es nicht.",
      );
    case "board_changed":
      return t(
        "The dashboard changed since this proposal. Ask Oscar to propose the change again from its current version.",
        "Das Dashboard hat sich seit diesem Vorschlag geändert. Bitte Oscar, die Änderung auf dem aktuellen Stand neu vorzuschlagen.",
      );
    case "board_spec_invalid":
      return t("The dashboard's layout is not valid.", "Der Aufbau des Dashboards ist ungültig.");
    case "artifact_not_available":
      return t(
        "Artifact blocks are available in Enterprise only.",
        "Artefakt-Blöcke gibt es nur in Enterprise.",
      );
    // A change to a dashboard may only add (§6.6): what is there stays.
    case "dataset_removed":
      return t(
        "A dashboard change may only add datasets; an existing dataset can't be removed.",
        "Eine Dashboard-Änderung darf nur Datensätze hinzufügen; ein bestehender Datensatz kann nicht entfernt werden.",
      );
    case "field_removed":
      return t(
        "A dashboard change may only add fields; an existing field can't be removed.",
        "Eine Dashboard-Änderung darf nur Felder hinzufügen; ein bestehendes Feld kann nicht entfernt werden.",
      );
    case "grain_changed":
      return t(
        "A dataset's grain can't change; add a new dataset instead.",
        "Die Granularität eines Datensatzes kann sich nicht ändern; leg stattdessen einen neuen Datensatz an.",
      );
    case "field_type_changed":
      return t(
        "A field's type can't change; add a new field instead.",
        "Der Typ eines Felds kann sich nicht ändern; leg stattdessen ein neues Feld an.",
      );
    case "currency_changed":
      return t(
        "A field's currency can't change; add a new field instead.",
        "Die Währung eines Felds kann sich nicht ändern; leg stattdessen ein neues Feld an.",
      );
    case "board_builder_only":
      return t(
        "Dashboards can only be proposed by Oscar.",
        "Nur Oscar kann Dashboards vorschlagen.",
      );
    default:
      return null;
  }
}

/** Why a step failed, from its `failedReason` code; null for an unknown one. */
export function builderStepReasonText(reason: string, t: Translate): string | null {
  const board = boardReasonText(reason, t);
  if (board) return board;
  switch (reason) {
    case "skill_requirements_missing":
      return t(
        "The skill needs a system this agent does not have. Add the system or leave the skill out.",
        "Der Skill braucht ein System, das dieser Agent nicht hat. Nimm das System dazu oder lass den Skill weg.",
      );
    case "runtime_lacks_skills":
      return t(
        "The agent's runtime cannot run skills.",
        "Die Laufzeit des Agenten kann keine Skills ausführen.",
      );
    case "trigger_invalid":
      return t(
        "The schedule or event is not valid.",
        "Der Zeitplan oder das Ereignis ist ungültig.",
      );
    case "trigger_needs_login":
      return t(
        "The event listens on the agent's own login for its system, and the agent has none yet. Choose one in the agent's tool settings.",
        "Das Ereignis hört auf das eigene Login des Agenten für sein System, und der Agent hat noch keins. Wähl eins in seinen Tool-Einstellungen.",
      );
    case "model_manual_only":
      return t(
        "This model may only answer chats, not run on a schedule or an event.",
        "Dieses Modell darf nur im Chat antworten, nicht nach Zeitplan oder auf ein Ereignis.",
      );
    case "system_outside_frame":
      return t(
        "A system is switched off or restricted for this department.",
        "Ein System ist für diese Abteilung abgeschaltet oder eingeschränkt.",
      );
    case "system_login_needed":
      return t(
        "A system needs a login chosen for this agent first. Set it up under Connections.",
        "Für ein System muss erst ein Login für diesen Agenten gewählt werden. Richte ihn unter Verbindungen ein.",
      );
    case "system_no_amount_limit":
      return t(
        "A system cannot report amounts, so it cannot take an amount limit.",
        "Ein System kann keine Beträge melden, also auch kein Betragslimit bekommen.",
      );
    default:
      return null;
  }
}

/** Why the agent (or, for `kind` "board", the dashboard) was not saved, in
 *  the member's words. */
export function builderRefusalText(
  code: string,
  step: number | null,
  t: Translate,
  reason?: string | null,
  kind: "agent" | "board" = "agent",
): string {
  const board = boardReasonText(code, t);
  if (board) return board;
  switch (code) {
    case "name_taken":
      return t("That name is already taken.", "Diesen Namen gibt es schon.");
    // Not a builder's: a held change whose person took the access back
    // (`approvals.service.decide_approval`).
    case "direct_access_revoked":
      return t(
        "The access for this change was revoked, so it can't be made. Reject it; Oscar can ask again.",
        "Der Zugriff für diese Änderung wurde entzogen, sie kann nicht mehr ausgeführt werden. Lehne sie ab; Oscar kann neu fragen.",
      );
    // Not a builder's either: an administrator blocked the system since.
    case "direct_access_blocked":
      return t(
        "Your administrators have blocked this system, so this change can't be made. Reject it.",
        "Die Administration hat dieses System gesperrt, die Änderung kann nicht ausgeführt werden. Lehne sie ab.",
      );
    case "department_unknown":
      return t("That department no longer exists.", "Diese Abteilung gibt es nicht mehr.");
    case "connection_not_allowed":
      return t(
        "A system is no longer connected or not released for this department.",
        "Ein System ist nicht mehr verbunden oder für diese Abteilung nicht freigegeben.",
      );
    case "not_shown":
      return t(
        "This proposal holds something this card cannot show you, so it is not used. Ask Oscar to propose it again.",
        "Dieser Vorschlag enthält etwas, das diese Karte dir nicht zeigen kann, und wird deshalb nicht verwendet. Bitte Oscar, ihn neu zu machen.",
      );
    case "system_not_shown":
      return t(
        "This change holds something about a system that this card cannot show you, such as a login, so it is not used. Choose the login in the agent's settings.",
        "Diese Änderung enthält etwas zu einem System, das diese Karte dir nicht zeigen kann, etwa einen Login, und wird deshalb nicht verwendet. Wähle den Login in den Einstellungen des Agenten.",
      );
    case "system_login_held":
      return t(
        "A login is already chosen for a system this change would switch on. Check the login and switch the system on in the agent's settings.",
        "Für ein System, das diese Änderung einschalten würde, ist schon ein Login gewählt. Prüfe den Login und schalte das System in den Einstellungen des Agenten ein.",
      );
    case "system_limits_held":
      return t(
        "This agent has older limits on a system that would be lost with this change. Change the systems in the agent's settings.",
        "Dieser Agent hat ältere Grenzen für ein System, die mit dieser Änderung verloren gingen. Ändere die Systeme in den Einstellungen des Agenten.",
      );
    case "model_not_allowed":
      return t(
        "The model is no longer available in the chat.",
        "Das Modell ist im Chat nicht mehr verfügbar.",
      );
    case "skill_not_allowed":
      return t("A skill is no longer available.", "Ein Skill ist nicht mehr verfügbar.");
    case "skill_needs_system":
      return t(
        "A skill needs a system this agent would not have.",
        "Ein Skill braucht ein System, das dieser Agent nicht hätte.",
      );
    case "secret_value":
      return t(
        "The text contains a credential. Remove it and set it up under Credentials.",
        "Der Text enthält ein Zugangsdatum. Entfern es und richte es unter Zugangsdaten ein.",
      );
    case "already_applied":
      return kind === "board"
        ? t("This dashboard was already saved.", "Dieses Dashboard wurde schon gespeichert.")
        : t("This agent was already created.", "Dieser Agent wurde schon angelegt.");
    case "expired":
      return t("This proposal has expired.", "Dieser Vorschlag ist abgelaufen.");
    case "changed":
      return t(
        "This proposal is no longer as you saw it, so it was not sent. Read it again, then send it.",
        "Dieser Vorschlag ist nicht mehr so, wie du ihn gesehen hast, und wurde nicht gesendet. Lies ihn noch einmal und sende ihn dann.",
      );
    case "system_blocked":
      return t(
        "This comes from a system your administrators have blocked, so nothing was done. It is possible again when the block ends.",
        "Das stammt aus einem System, das die Administration gesperrt hat. Es ist nichts passiert. Es geht wieder, wenn die Sperre endet.",
      );
    case "not_open":
      return t("This proposal is no longer open.", "Dieser Vorschlag ist nicht mehr offen.");
    case "superseded_concurrently":
      return t(
        "Replaced by a newer proposal meanwhile.",
        "Inzwischen durch einen neueren Vorschlag ersetzt.",
      );
    case "step_failed": {
      const why = reason ? builderStepReasonText(reason, t) : null;
      const n = (step ?? 0) + 1;
      if (kind === "board") {
        return why
          ? t(
              `Step ${n} could not be applied: ${why} Nothing was saved.`,
              `Schritt ${n} ließ sich nicht anwenden: ${why} Es wurde nichts gespeichert.`,
            )
          : t(
              `Step ${n} could not be applied. Nothing was saved.`,
              `Schritt ${n} ließ sich nicht anwenden. Es wurde nichts gespeichert.`,
            );
      }
      return why
        ? t(
            `Step ${n} could not be applied: ${why} Nothing was created.`,
            `Schritt ${n} ließ sich nicht anwenden: ${why} Es wurde nichts angelegt.`,
          )
        : t(
            `Step ${n} could not be applied. Nothing was created.`,
            `Schritt ${n} ließ sich nicht anwenden. Es wurde nichts angelegt.`,
          );
    }
    default:
      if (kind === "board") {
        return t(
          "The dashboard was not saved. Try again.",
          "Das Dashboard wurde nicht gespeichert. Versuch es noch einmal.",
        );
      }
      return t(
        "The agent was not created. Try again.",
        "Der Agent wurde nicht angelegt. Versuch es noch einmal.",
      );
  }
}

/** A proposal's basic setting in the person's words ("Vorsichtig" / …). */
export function builderBasicText(basic: string, t: (en: string, de?: string) => string): string {
  switch (basic) {
    case "vorsichtig":
      return t("Careful", "Vorsichtig");
    case "selbststaendig":
      return t("On its own", "Selbstständig");
    default:
      return t("Balanced", "Ausgewogen");
  }
}

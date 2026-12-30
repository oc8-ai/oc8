import { builderBasicText } from "@/lib/agent-builder-api";
import type { BuilderOwnActionDTO, BuilderRuleDTO } from "@/lib/agent-builder-api";
import { describeSchedule } from "@/lib/describe-cron";
import type { Translate } from "@/lib/tool-labels";

/** One field of a change of Oscar's (backend `api/v1/_changes.py`). */
export interface ChangeLineDTO {
  field: string;
  value: string;
}

/** What one operation changes. `lines` is null for a kind nobody made a list for, and
 *  missing for a reader who may not confirm it. */
export interface ChangeDTO {
  lines?: ChangeLineDTO[] | null;
  rules?: BuilderRuleDTO[];
  removed?: BuilderRuleDTO[];
  ownActions?: BuilderOwnActionDTO[];
}

/** What an operation does, in the person's words; an unknown kind stands for itself. */
export function operationText(kind: string, t: Translate): string {
  switch (kind) {
    case "agent.mission.set":
      return t("Change an agent's mission", "Auftrag eines Agenten ändern");
    case "agent.guardrails.set":
      return t("Change an agent's rules", "Regeln eines Agenten ändern");
    case "agent.create":
      return t("Create an agent", "Agenten anlegen");
    case "department.create":
      return t("Create a department", "Abteilung anlegen");
    case "trigger.create":
      return t("Add a trigger", "Auslöser anlegen");
    case "plugin.enable":
      return t("Switch on a capa", "Capa einschalten");
    case "integration.prepare":
      return t("Prepare an integration", "Integration vorbereiten");
    default:
      return kind;
  }
}

/** What a field is, for the person who confirms it; an unknown code stands for itself. */
export function changeLabel(field: string, t: Translate): string {
  switch (field) {
    case "permission":
      return t("Gets the permission", "Bekommt die Berechtigung");
    case "capa":
      return t("Capa", "Capa");
    case "integration":
      return t("Integration", "Integration");
    case "configuration":
      return t("Stored setup", "Hinterlegte Einrichtung");
    case "agent":
      return t("Agent", "Agent");
    case "department":
      return t("Department", "Abteilung");
    case "name":
      return t("Name", "Name");
    case "goal":
      return t("Goal", "Ziel");
    case "icon":
      return t("Icon", "Symbol");
    case "role_title":
      return t("Role", "Rolle");
    case "mission":
      return t("New mission", "Neuer Auftrag");
    case "starts":
      return t("Starts", "Startet");
    case "task":
      return t("Task", "Aufgabe");
    case "schedule":
      return t("Schedule", "Zeitplan");
    case "timezone":
      return t("Time zone", "Zeitzone");
    case "event_source":
      return t("Event from", "Ereignis von");
    case "event_type":
      return t("Event", "Ereignis");
    case "event_setting":
      return t("Setting of the event", "Einstellung des Ereignisses");
    case "precondition":
      return t("Only start if", "Nur starten, wenn");
    case "model":
      return t("Model", "Modell");
    case "skill":
      return t("Gets the skill", "Bekommt den Skill");
    case "system_on":
      return t("Switches on the system", "Schaltet das System ein");
    case "system_off":
      return t("Switches off the system", "Schaltet das System aus");
    case "narrowed":
      return t("Also set", "Außerdem gesetzt");
    case "basic":
      return t("Basic setting", "Grundeinstellung");
    case "title":
      return t("Dashboard", "Dashboard");
    case "description":
      return t("Description", "Beschreibung");
    case "board":
      return t("Contents of the dashboard", "Inhalt des Dashboards");
    default:
      return field;
  }
}

/** What a capa may do with a permission it asks for; an unknown one stands for itself. */
function permissionText(permission: string, t: Translate): string {
  switch (permission) {
    case "":
      return t("none", "keine");
    case "secrets:use":
      return t("use stored credentials", "hinterlegte Zugangsdaten verwenden");
    case "mcp:connect":
      return t("connect to an outside system", "sich mit einem fremden System verbinden");
    case "sandbox:run":
      return t("run programs in a sandbox", "Programme in einer Sandbox ausführen");
    case "knowledge:view":
      return t("read the knowledge", "das Wissen lesen");
    case "knowledge:write":
      return t("write to the knowledge", "in das Wissen schreiben");
    case "approvals:notify":
      return t("send notices about approvals", "Hinweise zu Freigaben verschicken");
    default:
      return permission;
  }
}

/** The value of a line, in words where it is a code of oc8's own. */
export function changeValue(line: ChangeLineDTO, t: Translate): string {
  switch (line.field) {
    case "permission":
      return permissionText(line.value, t);
    case "basic":
      return builderBasicText(line.value, t);
    case "starts":
      return line.value === "cron"
        ? t("by a schedule", "nach Zeitplan")
        : t("by an event", "durch ein Ereignis");
    case "schedule": {
      const said = describeSchedule(line.value, null, t);
      return said.includes(line.value) ? said : `${said} (${line.value})`;
    }
    default:
      // A credential in an older proposal (`copilot.redaction.HIDDEN`).
      return line.value.replace(/\[hidden\]$/, () => t("[hidden]", "[ausgeblendet]"));
  }
}

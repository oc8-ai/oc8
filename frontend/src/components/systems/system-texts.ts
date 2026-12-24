// The "System verbinden" window's wording: scopes, catalogue categories, why
// a scope is not offered and every refusal the connect calls answer with.
import { checkErrorText, saveErrorText } from "@/components/connections/texts";
import { ApiError } from "@/lib/api";
import { type ScopeRefusal, type SystemScope, connectTestFailure } from "@/lib/systems";

type T = (en: string, de: string) => string;

export function scopeLabel(scope: SystemScope, t: T): string {
  switch (scope) {
    case "agent":
      return t("Only this agent", "Nur dieser Agent");
    case "department":
      return t("The department", "Die Abteilung");
    case "org":
      return t("The whole organisation", "Die ganze Organisation");
  }
}

/** A catalogue category's chip label; a system without one is "Other". */
export function categoryLabel(category: string | null, t: T): string {
  switch (category) {
    case "erp":
      return t("ERP", "ERP");
    case "crm":
      return t("CRM", "CRM");
    case "communication":
      return t("Communication", "Kommunikation");
    case "office":
      return t("Office", "Office");
    case "development":
      return t("Development", "Entwicklung");
    case "content":
      return t("Content", "Inhalte");
    default:
      return t("Other", "Weitere");
  }
}

/** Why a scope is not offered (or was refused by the server). */
export function refusalText(reason: ScopeRefusal | string | null | undefined, t: T): string {
  switch (reason) {
    case "department_has_login":
      return t(
        "The department already has a login for this system. Its agents use it.",
        "Die Abteilung hat schon einen Zugang zu diesem System. Ihre Agenten nutzen ihn.",
      );
    case "org_has_login":
      return t(
        "The organisation already has a login for this system. Every department uses it.",
        "Die Organisation hat schon einen Zugang zu diesem System. Alle Abteilungen nutzen ihn.",
      );
    case "personal_department":
      return t(
        "A personal department cannot share a login. Connect it for this agent only.",
        "Eine persönliche Abteilung kann keinen Zugang teilen. Verbinde es nur für diesen Agenten.",
      );
    case "no_department":
      return t(
        "There is no department here to connect it for.",
        "Hier gibt es keine Abteilung, für die es verbunden werden kann.",
      );
    default:
      return t(
        "You may not connect this system for them. Ask an administrator.",
        "Du darfst dieses System dafür nicht verbinden. Frag eine Administratorin oder einen Administrator.",
      );
  }
}

/** Every refusal of `POST /systems/connect` and of a hire's `connect` list,
 *  in plain words. `label` turns a login field's key into its label. */
export function connectErrorText(err: unknown, t: T, label?: (key: string) => string): string {
  const failed = connectTestFailure(err);
  if (failed) return checkErrorText(failed, t);
  if (err instanceof ApiError) {
    const detail = (err.body as { detail?: unknown } | undefined)?.detail as
      | { code?: unknown; reason?: unknown }
      | undefined;
    switch (detail?.code) {
      case "scope_not_allowed":
        return refusalText(typeof detail.reason === "string" ? detail.reason : null, t);
      case "connect_in_progress":
        return t(
          "Someone is connecting this system right now. Please try again in a moment.",
          "Gerade verbindet jemand anderes dieses System. Bitte versuch es gleich noch einmal.",
        );
      case "department_required":
        return t(
          "Choose a department to connect it for.",
          "Wähle eine Abteilung, für die es verbunden werden soll.",
        );
      case "agent_required":
        return t(
          "Only this agent needs an agent. Open the window from the agent.",
          "„Nur dieser Agent“ braucht einen Agenten. Öffne das Fenster beim Agenten.",
        );
      case "connection_not_offered":
        return t(
          "This agent cannot use this system.",
          "Dieser Agent kann dieses System nicht nutzen.",
        );
      case "duplicate_system":
        return t(
          "This system is listed twice. Connect it only once.",
          "Dieses System ist doppelt aufgeführt. Verbinde es nur einmal.",
        );
    }
    if (err.status === 404) {
      return t(
        "This system is not available here. Ask an administrator.",
        "Dieses System ist hier nicht verfügbar. Frag eine Administratorin oder einen Administrator.",
      );
    }
  }
  return saveErrorText(err, t, "save", label);
}

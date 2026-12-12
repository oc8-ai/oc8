// A refused rule set in words (`agents_write.refuse_rule`: `{error, index,
// detail}`): the save of "Was darf er?" and an accepted rule suggestion
// answer with it.
import { ApiError } from "@/lib/api";

type T = (en: string, de: string) => string;

/** A refused save in words: the rule's position and why
 *  (`agents_write.refuse_rule`: `{error, index, detail}`). */
export function describeRuleSaveError(
  error: unknown,
  t: T,
  { withPosition = true }: { withPosition?: boolean } = {},
): string {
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
      withPosition && typeof detail.index === "number"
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

import { ApiError } from "@/lib/api";
import type { CopilotNoteDTO } from "@/lib/hooks-copilot";

type T = (en: string, de: string) => string;

export interface NoteRefusal {
  code?: string;
  /** Those the person has to decide about. */
  notes: Pick<CopilotNoteDTO, "id" | "content">[];
}

export function noteRefusal(error: unknown): NoteRefusal {
  const body = error instanceof ApiError ? error.body : undefined;
  const detail = (body as { detail?: Partial<NoteRefusal> } | undefined)?.detail;
  return { code: detail?.code, notes: Array.isArray(detail?.notes) ? detail.notes : [] };
}

/** Why a note of the person's could not be changed (`_note_errors` on the server). */
export function noteErrorText(t: T, error: unknown): string {
  switch (noteRefusal(error).code) {
    case "similar_notes":
      return t(
        "There is a similar note. Nothing is saved yet.",
        "Es gibt schon eine ähnliche Notiz. Noch ist nichts gespeichert.",
      );
    case "always_full":
      return t(
        "At most 20 notes and 2,000 characters can always be present. Shorten or merge some, or have this one looked up.",
        "Höchstens 20 Notizen und 2.000 Zeichen können immer dabei sein. Kürze oder verbinde welche, oder lass diese nachschlagen.",
      );
    case "note_busy":
      return t(
        "Oscar is changing this note right now. Try again in a moment.",
        "Oscar ändert diese Notiz gerade. Versuch es gleich noch einmal.",
      );
    case "note_changed":
      return t(
        "The note was changed in the meantime. Reload the page.",
        "Die Notiz wurde inzwischen geändert. Lade die Seite neu.",
      );
    case "note_blocked":
      return t(
        "This note is from a system your administrators have blocked for personal logins. Until the block ends you can only delete it.",
        "Diese Notiz stammt aus einem System, das die Administration für persönliche Zugänge gesperrt hat. Bis die Sperre endet, kannst du sie nur löschen.",
      );
    case "newer_note_blocked":
      return t(
        "There is a newer version of this note, from a system your administrators have blocked for personal logins. You can bring this one back when the block ends.",
        "Es gibt eine neuere Fassung dieser Notiz aus einem System, das die Administration für persönliche Zugänge gesperrt hat. Du kannst diese hier zurückholen, wenn die Sperre endet.",
      );
    case "credential":
      return t(
        "A note can't hold a password, a key or other credentials.",
        "Eine Notiz darf kein Passwort, keinen Schlüssel und keine anderen Zugangsdaten enthalten.",
      );
    case "past_end":
      return t("The last day is in the past.", "Der letzte Tag liegt in der Vergangenheit.");
    case "far_end":
      return t("That day is too far away.", "Dieser Tag liegt zu weit in der Zukunft.");
    case "lesson_too_long":
      return t(
        "That is too long for something Oscar learned. Shorten it.",
        "Das ist zu lang für etwas, das Oscar gelernt hat. Kürze es.",
      );
    default:
      return t("Couldn't save the change.", "Die Änderung konnte nicht gespeichert werden.");
  }
}

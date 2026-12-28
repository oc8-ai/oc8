// The words of "Who's who".
import { ApiError } from "@/lib/api";
import { refusalCode } from "@/lib/data-rights-api";
import type { TypedEntry } from "@/lib/directory-api";

type T = (en: string, de: string) => string;

export const directoryName = (t: T) => t("Who's who", "Wer ist wer");

/** Of a hidden person whose name is not kept. */
export const namelessText = (t: T) =>
  t("Hidden person, name not kept", "Ausgeblendete Person, Name nicht gespeichert");

export const withoutMicrosoftText = (t: T) =>
  t(
    "As long as nobody comes from Microsoft, everybody with access to oc8 is listed too.",
    "Solange niemand aus Microsoft kommt, stehen auch alle mit Zugang zu oc8 in der Liste.",
  );

/** Whether the server said no, so that nothing was changed. Without an answer, or with a
 *  failure of its own, it may have been all the same. */
export const isRefused = (error: unknown) =>
  error instanceof ApiError && error.status >= 400 && error.status < 500;

export const notKnownText = (isNew: boolean, t: T) =>
  isNew
    ? t(
        "It is not known whether the entry was saved. Please look in the list whether it is there.",
        "Es ist nicht bekannt, ob der Eintrag gespeichert wurde. Bitte sieh in der Liste nach, ob er da ist.",
      )
    : t(
        "It is not known whether the change was saved. Please look in the list whether the change is there.",
        "Es ist nicht bekannt, ob die Änderung gespeichert wurde. Bitte sieh in der Liste nach, ob sie da ist.",
      );

/** oc8 knows somebody hidden by their Microsoft account and their account in oc8, as far as
 *  it knows that these are one person, and never by name. So also somebody linked can come
 *  back, with a new account at Microsoft. */
export const mayShowAgainText = (t: T) =>
  t(
    "Hidden people can show again after a change at Microsoft, a restored backup, or switching on or off. Please check the list then.",
    "Ausgeblendete Personen können wieder erscheinen: nach einer Änderung bei Microsoft, einer Wiederherstellung aus einer Sicherung oder dem Ein- oder Ausschalten. Bitte prüfe die Liste dann.",
  );

export const failedText = (t: T) =>
  t("That did not work. Please try again.", "Das hat nicht geklappt. Bitte versuch es erneut.");

/** Why an entry was not changed; never the raw words. */
export function entryErrorText(error: unknown, t: T): string {
  if (refusalCode(error) === "fetched") {
    return t(
      "This entry comes from Microsoft. Here it can only be hidden.",
      "Dieser Eintrag kommt aus Microsoft. Hier lässt er sich nur ausblenden.",
    );
  }
  if (refusalCode(error) === "nothing_to_see") {
    return t("This entry is no longer there.", "Diesen Eintrag gibt es nicht mehr.");
  }
  return failedText(t);
}

export type Field = keyof TypedEntry;
export type FieldErrors = Partial<Record<Field, string>>;

const FIELDS: Record<string, Field> = {
  name: "name",
  department: "department",
  jobTitle: "jobTitle",
  job_title: "jobTitle",
  memberId: "memberId",
  member_id: "memberId",
};

export const nameMissingText = (t: T) => t("Please type a name.", "Bitte gib einen Namen ein.");

function fieldText(field: Field, kind: unknown, t: T): string {
  if (kind === "string_too_long") return t("This is too long.", "Das ist zu lang.");
  if (field === "memberId") return memberGoneText(t);
  if (kind === "value_error") {
    return t(
      "No email address here: everybody sees this.",
      "Hier keine E-Mail-Adresse: Das sehen alle.",
    );
  }
  return field === "name"
    ? nameMissingText(t)
    : t("This cannot be saved like that.", "Das lässt sich so nicht speichern.");
}

const memberGoneText = (t: T) =>
  t("This person is no longer in oc8.", "Diese Person ist nicht mehr in oc8.");

/** What is wrong with which field, as the server says it. Empty: it is not about one. */
export function fieldErrors(error: unknown, t: T): FieldErrors {
  if (refusalCode(error) === "unknown_member") return { memberId: memberGoneText(t) };
  if (refusalCode(error) === "member_has_entry") {
    return {
      memberId: t("This person has an entry already.", "Diese Person hat schon einen Eintrag."),
    };
  }
  if (!(error instanceof ApiError) || error.status !== 422) return {};
  const detail = (error.body as { detail?: unknown } | null | undefined)?.detail;
  if (!Array.isArray(detail)) return {};
  const found: FieldErrors = {};
  for (const { loc, type } of detail as { loc?: unknown[]; type?: unknown }[]) {
    const field = FIELDS[String(loc?.[1])];
    if (field && !found[field]) found[field] = fieldText(field, type, t);
  }
  return found;
}

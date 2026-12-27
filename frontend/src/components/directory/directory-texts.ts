// The words of "Who's who".
import { ApiError } from "@/lib/api";
import { refusalCode } from "@/lib/data-rights-api";
import type { TypedEntry } from "@/lib/directory-api";

type T = (en: string, de: string) => string;

export const directoryName = (t: T) => t("Who's who", "Wer ist wer");

/** Of a hidden person whose name is not kept. */
export const namelessText = (t: T) =>
  t("Hidden person, name not kept", "Ausgeblendete Person, Name nicht gespeichert");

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
  mail: "mail",
  memberId: "memberId",
  member_id: "memberId",
};

export const nameMissingText = (t: T) => t("Please type a name.", "Bitte gib einen Namen ein.");

function fieldText(field: Field, kind: unknown, t: T): string {
  if (kind === "string_too_long") return t("This is too long.", "Das ist zu lang.");
  if (field === "mail") return t("This is not an email address.", "Das ist keine E-Mail-Adresse.");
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

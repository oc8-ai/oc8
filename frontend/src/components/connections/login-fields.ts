// The rules every form that creates or edits a tool login follows (the
// credential picker in setups, the Connections page's login assistant), so
// the two cannot drift: what a field shows is what is sent, a `url` field
// never shows an address that could pass for a value, and a required field
// is marked and blocks saving while empty.
import type { LoginFieldChoices } from "@/lib/connections";
import { resolveTranslation } from "@/lib/i18n";

/** A `url` field's placeholder: an address that cannot be mistaken for a
 *  value already filled in (a local address looked like one, and an empty
 *  URL got saved). */
export const URL_PLACEHOLDER = "https://your-company.example.com";

/** Show a field only while the select field `field` of the same form holds
 *  one of `any_of`. Passed through from the manifest, so snake_case. */
export interface ShownWhen {
  field: string;
  any_of: string[];
}

export interface LoginField extends LoginFieldChoices {
  key: string;
  label: string;
  kind: string;
  required?: boolean;
  default?: string;
  placeholder?: string;
  shown_when?: ShownWhen | null;
  label_translations?: Record<string, string>;
  placeholder_translations?: Record<string, string>;
}

/** Whether a field is shown for the form's values: the select it depends on
 *  holds one of the listed values (its default while still unset). */
export function fieldShown(
  field: LoginField,
  values: Readonly<Record<string, string>>,
  fields: readonly LoginField[],
): boolean {
  const cond = field.shown_when;
  if (!cond) return true;
  const controller = fields.find((f) => f.key === cond.field);
  const value = (values[cond.field] ?? "").trim() || controller?.default || "";
  return cond.any_of.includes(value);
}

/** The fields to render for the form's values, in order. */
export function shownFields<T extends LoginField>(
  fields: readonly T[],
  values: Readonly<Record<string, string>>,
): T[] {
  return fields.filter((f) => fieldShown(f, values, fields));
}

/** The placeholder a login field shows. */
export function loginFieldPlaceholder(field: LoginField, lang: string): string | undefined {
  if (field.kind === "url") return URL_PLACEHOLDER;
  return field.placeholder
    ? resolveTranslation(field.placeholder, field.placeholder_translations, lang)
    : undefined;
}

/** The field's label in the viewer's language. */
export function loginFieldLabel(
  field: Pick<LoginField, "label" | "label_translations">,
  lang: string,
): string {
  return resolveTranslation(field.label, field.label_translations, lang);
}

/** Whether a field's control is a group of controls: a form names it by its
 *  own label and must not wrap it in a `<label>`, which would name and focus
 *  only the first control inside. */
export function isFieldGroup(field: { kind: string }): boolean {
  return field.kind === "access_list";
}

/** What a NEW login starts with, put into the form's state: the preselection,
 *  else the default. An edit shows what is stored instead; there a missing
 *  value means the default, never the preselection. */
export function initialLoginValues(fields: readonly LoginField[]): Record<string, string> {
  return Object.fromEntries(
    fields.flatMap((f) => {
      const start = f.preselect || f.default;
      return start ? [[f.key, String(start)] as const] : [];
    }),
  );
}

/** The values an edit sends: all but the access lists nobody changed. The
 *  server judges every list it is sent, so one it no longer accepts would
 *  block a rename or a new password; left out, it stays as it is stored. */
export function editedLoginValues(
  fields: readonly LoginField[],
  values: Readonly<Record<string, string>>,
  stored: Readonly<Record<string, string>>,
): Record<string, string> {
  const untouched = new Set(
    fields
      .filter((f) => f.kind === "access_list" && (values[f.key] ?? "") === (stored[f.key] ?? ""))
      .map((f) => f.key),
  );
  return Object.fromEntries(Object.entries(values).filter(([key]) => !untouched.has(key)));
}

/** A field key as its label, for messages; an unknown key stays as it is. */
export function loginFieldLabelOf(
  fields: readonly LoginField[],
  lang: string,
): (key: string) => string {
  return (key) => {
    const field = fields.find((f) => f.key === key);
    return field ? loginFieldLabel(field, lang) : key;
  };
}

/** The required fields left empty. `keepSecrets`: editing a stored login,
 *  where an empty secret field keeps the stored secret. */
export function emptyRequiredFields(
  fields: readonly LoginField[],
  values: Readonly<Record<string, string>>,
  { keepSecrets = false }: { keepSecrets?: boolean } = {},
): LoginField[] {
  return fields.filter(
    (f) =>
      f.required &&
      fieldShown(f, values, fields) &&
      !(keepSecrets && f.kind === "password") &&
      !(values[f.key] ?? "").trim(),
  );
}

/** The `url` fields filled with something that is no http(s) address -- the
 *  server refuses them too (422 `credential_url_scheme`). E2E N4: a provider
 *  saved as `api.opaas.ai` failed every model check later, unexplained. */
export function urlFieldsWithoutScheme(
  fields: readonly LoginField[],
  values: Readonly<Record<string, string>>,
): LoginField[] {
  return fields.filter((f) => {
    const value = (values[f.key] ?? "").trim();
    return (
      f.kind === "url" &&
      value !== "" &&
      fieldShown(f, values, fields) &&
      !/^https?:\/\/[^/\s]+/i.test(value)
    );
  });
}

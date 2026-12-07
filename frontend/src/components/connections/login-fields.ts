// The rules every form that creates or edits a tool login follows (the
// credential picker in setups, the Connections page's login assistant), so
// the two cannot drift: what a field shows is what is sent, a `url` field
// never shows an address that could pass for a value, and a required field
// is marked and blocks saving while empty.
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

export interface LoginField {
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
export function loginFieldLabel(field: LoginField, lang: string): string {
  return resolveTranslation(field.label, field.label_translations, lang);
}

/** The defaults a new login starts with, put into the form's state. */
export function initialLoginValues(fields: readonly LoginField[]): Record<string, string> {
  return Object.fromEntries(
    fields.filter((f) => f.default).map((f) => [f.key, String(f.default)] as const),
  );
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

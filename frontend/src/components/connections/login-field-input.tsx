import { useEffect, type InputHTMLAttributes } from "react";
import { resolveTranslation, useLang } from "@/lib/i18n";
import { AccessListInput } from "./access-list-input";
import type { LoginField } from "./login-fields";

type Props = Omit<InputHTMLAttributes<HTMLInputElement>, "value" | "onChange" | "type"> & {
  field: Pick<LoginField, "kind"> & Partial<LoginField>;
  value: string;
  onChange: (value: string) => void;
};

/** Protocol and encryption names a login type lists as raw values. */
const KNOWN_OPTIONS: Record<string, string> = {
  imap: "IMAP",
  pop3: "POP3",
  smtp: "SMTP",
  ssl: "SSL/TLS",
  tls: "TLS",
  starttls: "STARTTLS",
  none: "None",
};

/** A select choice as the person reads it: a known protocol name, else the
 *  raw value humanised (`read_only` -> "Read only"). The value submitted
 *  stays the raw one (E2E N10). */
export function optionLabel(option: string): string {
  const known = KNOWN_OPTIONS[option.toLowerCase()];
  if (known) return known;
  const words = option.replace(/[_-]+/g, " ").trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : option;
}

/** One login field's control: a `select` field (a login type's fixed
 *  choices, e.g. a mailbox's protocol) as a select, an `access_list` as rows
 *  of entries with a level each, everything else as an input of its kind.
 *  Every form that edits a login renders its fields through this, so a field
 *  kind is not a text box in one of them. */
export function LoginFieldInput({ field, value, onChange, placeholder, ...rest }: Props) {
  const { lang } = useLang();
  const isSelect = field.kind === "select";
  const seed = isSelect && !value && field.default ? field.default : null;
  // A select shows its default as chosen: put it into the form's state too,
  // so a login saved without touching it submits what it showed.
  useEffect(() => {
    if (seed !== null) onChange(seed);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- seed once per value
  }, [seed]);

  if (field.kind === "access_list") {
    return (
      <AccessListInput
        field={{ ...field, label: field.label ?? "" }}
        value={value}
        onChange={onChange}
        disabled={rest.disabled}
        className={rest.className}
        aria-describedby={rest["aria-describedby"]}
      />
    );
  }
  if (isSelect) {
    const labelOf = (option: string) => {
      const label = field.option_labels?.[option];
      return label
        ? resolveTranslation(label, field.option_labels_translations?.[option], lang)
        : optionLabel(option);
    };
    const options = field.options ?? [];
    const current = value || field.default || "";
    return (
      <select
        id={rest.id}
        name={rest.name}
        disabled={rest.disabled}
        required={rest.required}
        autoFocus={rest.autoFocus}
        aria-invalid={rest["aria-invalid"]}
        aria-label={rest["aria-label"]}
        aria-describedby={rest["aria-describedby"]}
        className={rest.className}
        value={current}
        onChange={(event) => onChange(event.target.value)}
      >
        {!options.includes(current) && <option value={current}>{labelOf(current)}</option>}
        {options.map((option) => (
          <option key={option} value={option}>
            {labelOf(option)}
          </option>
        ))}
      </select>
    );
  }
  return (
    <input
      {...rest}
      type={field.kind === "password" ? "password" : field.kind === "url" ? "url" : "text"}
      value={value}
      placeholder={placeholder}
      onChange={(event) => onChange(event.target.value)}
    />
  );
}

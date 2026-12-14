// Moving the focus to a field of the inspector, for a problem's "show me":
// the element with `data-field-key`, or the first control inside it, or else
// the inspector itself (which is focusable for this).

const CONTROL = "input, select, textarea, button, [tabindex]:not([tabindex='-1'])";

export function focusFieldIn(root: HTMLElement, fieldKey: string | undefined): void {
  const field = fieldKey
    ? Array.from(root.querySelectorAll<HTMLElement>("[data-field-key]")).find(
        (el) => el.dataset.fieldKey === fieldKey,
      )
    : undefined;
  const target = field?.matches(CONTROL) ? field : field?.querySelector<HTMLElement>(CONTROL);
  (target ?? root).focus();
}

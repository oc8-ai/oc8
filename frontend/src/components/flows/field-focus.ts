// Moving the focus to a field of the inspector, for a problem's "show me":
// the element with `data-field-key` (anywhere in the inspector, its header
// too), or the first control inside it, or else the inspector itself (which
// is focusable for this). A field inside a folded section opens it first.

/** What a folded section opens on (`InspectorSection`). */
export const REVEAL_EVENT = "flow-inspector-reveal";

const FORM_CONTROL = "input, select, textarea, [role=radio][tabindex='0']";
const CONTROL = "input, select, textarea, button, [tabindex]:not([tabindex='-1'])";

export function focusFieldIn(root: HTMLElement, fieldKey: string | undefined): void {
  const scope = root.closest<HTMLElement>("[data-flow-inspector]") ?? root;
  const field = fieldKey
    ? Array.from(scope.querySelectorAll<HTMLElement>("[data-field-key]")).find(
        (el) => el.dataset.fieldKey === fieldKey,
      )
    : undefined;
  // The field's own control before any button beside it (an ⓘ, a menu).
  const target = field?.matches(CONTROL)
    ? field
    : (field?.querySelector<HTMLElement>(FORM_CONTROL) ??
      field?.querySelector<HTMLElement>(CONTROL));
  if (!target) {
    root.focus();
    return;
  }
  const folded = target.closest<HTMLElement>("[data-section-body][hidden]");
  if (folded) {
    folded.dispatchEvent(new Event(REVEAL_EVENT));
    // Shown once the section has rendered open.
    setTimeout(() => target.focus(), 0);
    return;
  }
  target.focus();
}

// The inspector's building blocks: a section that folds (Who, Task, Result,
// Advanced), a field with its one-line hint, an ⓘ for the rest, and the
// problems that field has.

import { ChevronRight, Info } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";

import { REVEAL_EVENT } from "@/components/flows/field-focus";
import type { FlowProblem } from "@/components/flows/flow-draft";
import { HINT } from "@/components/flows/inspector/fields";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

/** A section under a heading that opens and closes it. Folded, its fields
 *  stay in the page but hidden, so a problem's "show me" can open it. */
export function InspectorSection({
  name,
  title,
  defaultOpen = true,
  problemCount = 0,
  children,
}: {
  /** `data-section`, for tests and styling. */
  name: string;
  title: string;
  defaultOpen?: boolean;
  /** Shown on the heading while folded, so nothing to fix hides in it. */
  problemCount?: number;
  children: ReactNode;
}) {
  const t = useT();
  const [open, setOpen] = useState(defaultOpen);
  const toggle = useId();
  const body = useId();
  const region = useRef<HTMLDivElement>(null);
  // A problem's "show me" opens it (`focusFieldIn`).
  useEffect(() => {
    const el = region.current;
    const reveal = () => setOpen(true);
    el?.addEventListener(REVEAL_EVENT, reveal);
    return () => el?.removeEventListener(REVEAL_EVENT, reveal);
  }, []);
  return (
    <section
      data-section={name}
      className="grid gap-2 border-t border-border pt-2 first:border-t-0 first:pt-0"
    >
      <h3 className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
        <button
          id={toggle}
          type="button"
          aria-expanded={open}
          aria-controls={body}
          onClick={() => setOpen((o) => !o)}
          className="flex w-full items-center gap-1 rounded-sm py-0.5 text-left hover:text-foreground"
        >
          <ChevronRight
            className={cn("h-3.5 w-3.5 shrink-0 transition-transform", open && "rotate-90")}
            aria-hidden
          />
          {title}
          {!open && problemCount > 0 && (
            <span className="ml-auto rounded-full bg-[color:var(--status-error)]/15 px-1.5 text-[10px] normal-case tracking-normal text-[color:var(--status-error)]">
              {t(`${problemCount} to fix`, `${problemCount} zu beheben`)}
            </span>
          )}
        </button>
      </h3>
      <div
        ref={region}
        id={body}
        role="region"
        aria-labelledby={toggle}
        data-section-body=""
        hidden={!open}
        className="grid gap-3"
      >
        {children}
      </div>
    </section>
  );
}

/** One field: its label (with an ⓘ for `info`), the control, a one-line
 *  `hint`, and what is wrong with it. `fieldKey` is what problems name it
 *  by (`data-field-key`). */
export function Field({
  fieldKey,
  label,
  hint,
  info,
  problems = [],
  children,
}: {
  fieldKey?: string;
  label?: ReactNode;
  hint?: string;
  info?: string;
  problems?: FlowProblem[];
  children: ReactNode;
}) {
  const problemsId = useId();
  const box = useRef<HTMLDivElement>(null);
  const invalid = problems.length > 0;
  // The field's controls say they are invalid and point at what is wrong
  // (`aria-invalid`, `aria-describedby`). They are any control, so this is
  // set on them here rather than by each, again whenever controls appear
  // (an agent list that has loaded).
  useLayoutEffect(() => {
    const root = box.current;
    if (!root) return;
    const apply = () => markControls(root, problemsId, invalid);
    apply();
    const observer = new MutationObserver(apply);
    observer.observe(root, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [problemsId, invalid]);
  return (
    <div ref={box} data-field-key={fieldKey} className="grid min-w-0 gap-1.5">
      {(label || info) && (
        <div className="flex min-w-0 items-center gap-1">
          {label && <span className="min-w-0 truncate">{label}</span>}
          {info && <InfoTip about={typeof label === "string" ? label : ""} text={info} />}
        </div>
      )}
      {children}
      {hint && <p className={cn(HINT, "truncate")}>{hint}</p>}
      <FieldProblems id={problemsId} problems={problems} />
    </div>
  );
}

function markControls(root: HTMLElement, problemsId: string, invalid: boolean) {
  for (const el of root.querySelectorAll<HTMLElement>(PROBLEM_TARGETS)) {
    const others = (el.getAttribute("aria-describedby") ?? "")
      .split(" ")
      .filter((id) => id && id !== problemsId);
    const ids = invalid ? [...others, problemsId] : others;
    if (ids.length) el.setAttribute("aria-describedby", ids.join(" "));
    else el.removeAttribute("aria-describedby");
    if (invalid) {
      el.setAttribute("aria-invalid", "true");
      el.dataset.problemInvalid = "";
    } else if (el.dataset.problemInvalid !== undefined) {
      el.removeAttribute("aria-invalid");
      delete el.dataset.problemInvalid;
    }
  }
}

/** What a field's problems describe: its own entry controls, not a search
 *  box, a checkbox or a button beside them. */
const PROBLEM_TARGETS =
  "input:not([type=search]):not([type=checkbox]):not([type=radio]), select, textarea, [role=radiogroup]";

/** A field's problems, in red under it. */
export function FieldProblems({ problems, id }: { problems: FlowProblem[]; id?: string }) {
  if (problems.length === 0) return null;
  return (
    <ul id={id} className="grid gap-0.5">
      {problems.map((p) => (
        <li key={p.message} className="text-[11px] text-[color:var(--status-error)]">
          {p.inline ?? p.message}
        </li>
      ))}
    </ul>
  );
}

/** ⓘ: the rest of a field's help, on hover or focus. */
export function InfoTip({ about, text }: { about: string; text: string }) {
  const t = useT();
  return (
    <TooltipProvider delayDuration={150}>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            aria-label={about ? t(`About ${about}`, `Mehr zu ${about}`) : t("More", "Mehr")}
            className="shrink-0 rounded-full text-muted-foreground hover:text-foreground"
          >
            <Info className="h-3 w-3" aria-hidden />
          </button>
        </TooltipTrigger>
        <TooltipContent className="max-w-xs whitespace-normal">{text}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

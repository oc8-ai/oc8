// A choice among cards (an agent, a department): one radio group, arrow keys
// move and choose, the chosen card is the one Tab reaches.

import { Check } from "lucide-react";
import { useId, useRef, type KeyboardEvent, type ReactNode } from "react";

import { cn } from "@/lib/utils";

export interface CardOption {
  id: string;
  name: string;
  /** Under the name: an agent's department. */
  detail?: string;
  /** Before the name: an avatar or an icon. */
  icon?: ReactNode;
  /** A choice still shown but no longer offered (since gone). */
  stale?: boolean;
}

export function CardPicker({
  label,
  value,
  options,
  onChange,
  empty,
}: {
  label: string;
  value: string;
  options: CardOption[];
  onChange: (id: string, option: CardOption) => void;
  /** Said where there is nothing to choose. */
  empty?: string;
}) {
  const ids = useId();
  const list = useRef<HTMLDivElement>(null);
  const chosen = options.findIndex((o) => o.id === value);
  const focusable = chosen >= 0 ? chosen : 0;

  const move = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    const to =
      event.key === "ArrowDown" || event.key === "ArrowRight"
        ? index + 1
        : event.key === "ArrowUp" || event.key === "ArrowLeft"
          ? index - 1
          : event.key === "Home"
            ? 0
            : event.key === "End"
              ? options.length - 1
              : null;
    if (to === null) return;
    event.preventDefault();
    const next = (to + options.length) % options.length;
    onChange(options[next].id, options[next]);
    list.current?.querySelectorAll<HTMLButtonElement>("[role=radio]")[next]?.focus();
  };

  if (options.length === 0) {
    return <p className="text-xs text-muted-foreground">{empty}</p>;
  }
  return (
    <div
      ref={list}
      role="radiogroup"
      aria-label={label}
      className="grid max-h-56 gap-1 overflow-y-auto pr-0.5"
    >
      {options.map((o, i) => {
        const on = o.id === value;
        return (
          <button
            key={o.id}
            type="button"
            role="radio"
            aria-checked={on}
            aria-label={o.name}
            aria-describedby={o.detail ? `${ids}-${i}` : undefined}
            tabIndex={i === focusable ? 0 : -1}
            onClick={() => onChange(o.id, o)}
            onKeyDown={(e) => move(e, i)}
            className={cn(
              "flex min-w-0 items-center gap-2 rounded-md border px-2 py-1.5 text-left transition",
              on
                ? "border-primary bg-primary/10"
                : "border-border bg-background hover:border-primary/50",
              o.stale && "opacity-70",
            )}
          >
            {o.icon}
            <span className="grid min-w-0 flex-1">
              <span className="truncate text-sm">{o.name}</span>
              {o.detail && (
                <span id={`${ids}-${i}`} className="truncate text-[11px] text-muted-foreground">
                  {o.detail}
                </span>
              )}
            </span>
            {on && <Check className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden />}
          </button>
        );
      })}
    </div>
  );
}

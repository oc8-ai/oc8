// The composer's send while an answer runs, as one icon button that opens a
// small keyboard menu (role="menu": arrows move, Enter picks, Esc closes and
// returns focus), so the choices never widen the composer's row on a phone.
import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";

import { cn } from "@/lib/utils";

export interface SendMenuItem {
  id: string;
  label: string;
  hint?: string;
  icon?: ReactNode;
  onSelect: () => void;
}

export function SendMenu({
  items,
  label,
  menuLabel,
  className,
  children,
  shown = true,
  returnFocus,
}: {
  items: SendMenuItem[];
  /** The trigger's accessible name. */
  label: string;
  menuLabel: string;
  className: string;
  children: ReactNode;
  /** Whether the menu's layer is shown; going inactive closes the menu. */
  shown?: boolean;
  /** Where focus goes when the menu closes with focus inside it. */
  returnFocus?: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const root = useRef<HTMLDivElement>(null);
  const openRef = useRef(false);
  openRef.current = open;
  const trigger = useRef<HTMLButtonElement>(null);
  const refs = useRef<Array<HTMLButtonElement | null>>([]);

  useEffect(() => {
    if (open) refs.current[active]?.focus();
  }, [open, active]);

  // The layer went inert (the answer ended, the draft was cleared): close,
  // and keep focus from falling to the page if it was in the menu.
  useEffect(() => {
    if (shown) return;
    const focus = document.activeElement;
    // An element that goes inert may already have lost focus to the page.
    if (openRef.current && (root.current?.contains(focus) || focus === document.body)) {
      returnFocus?.();
    }
    setOpen(false);
  }, [shown, returnFocus]);

  // A tap outside closes it.
  useEffect(() => {
    if (!open) return;
    const away = (e: PointerEvent) => {
      if (root.current && !root.current.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", away);
    return () => document.removeEventListener("pointerdown", away);
  }, [open]);

  function close() {
    setOpen(false);
    trigger.current?.focus();
  }

  function choose(item: SendMenuItem | undefined) {
    close();
    item?.onSelect();
  }

  function onKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      setActive((i) => (i + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length);
    } else if (e.key === "Home" || e.key === "End") {
      e.preventDefault();
      setActive(e.key === "Home" ? 0 : items.length - 1);
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      close();
    } else if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      choose(items[active]);
    } else if (e.key === "Tab") {
      setOpen(false);
    }
  }

  return (
    <div ref={root} className="relative size-full">
      <button
        ref={trigger}
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={label}
        onClick={() => {
          setActive(0);
          setOpen((v) => !v);
        }}
        className={className}
      >
        {children}
      </button>
      {open && (
        <div
          role="menu"
          aria-label={menuLabel}
          onKeyDown={onKeyDown}
          className="absolute bottom-full right-0 z-50 mb-1 w-64 rounded-lg border border-border bg-popover p-1 shadow-lg"
        >
          {items.map((item, i) => (
            <button
              key={item.id}
              ref={(el) => {
                refs.current[i] = el;
              }}
              type="button"
              role="menuitem"
              tabIndex={i === active ? 0 : -1}
              onClick={() => choose(item)}
              className={cn(
                "flex min-h-11 w-full items-center gap-2 rounded-md px-2 text-left text-sm hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                i === active && "bg-muted",
              )}
            >
              {item.icon}
              <span className="min-w-0">
                <span className="block">{item.label}</span>
                {item.hint && (
                  <span className="block text-xs text-muted-foreground">{item.hint}</span>
                )}
              </span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

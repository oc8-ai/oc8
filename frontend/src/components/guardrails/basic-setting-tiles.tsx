import { useRef } from "react";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import type { BasicSetting } from "@/lib/guardrail-rules";

/** The three basic settings, each with its one-line hint. They are live:
 *  every row the person has not set follows the one picked. None of them
 *  lets a deleting or irreversible action run on its own. */
export function BasicSettingTiles({
  value,
  onChange,
  readonly = false,
}: {
  value: BasicSetting;
  onChange: (next: BasicSetting) => void;
  readonly?: boolean;
}) {
  const t = useT();
  const buttons = useRef<(HTMLButtonElement | null)[]>([]);
  const tiles: { value: BasicSetting; label: string; hint: string }[] = [
    {
      value: "vorsichtig",
      label: t("Careful", "Vorsichtig"),
      hint: t("Asks before every change.", "Fragt vor jeder Änderung nach."),
    },
    {
      value: "ausgewogen",
      label: t("Balanced", "Ausgewogen"),
      hint: t(
        "Routine on its own, anything delicate with approval.",
        "Routine allein, Heikles mit Freigabe.",
      ),
    },
    {
      value: "selbststaendig",
      label: t("Independent", "Selbstständig"),
      hint: t(
        "Acts on its own; deleting only with approval.",
        "Handelt allein, Löschen nur mit Freigabe.",
      ),
    },
  ];
  return (
    <div>
      <div className="mb-1.5 text-xs uppercase tracking-wider text-muted-foreground">
        {t("Starting point", "Ausgangspunkt")}
      </div>
      <div
        role={readonly ? undefined : "radiogroup"}
        aria-label={t("Starting point", "Ausgangspunkt")}
        className="grid gap-2 sm:grid-cols-3"
      >
        {tiles.map((tile, index) => {
          const on = tile.value === value;
          const body = (
            <>
              <span className="flex items-center gap-2 text-sm font-medium">
                <span
                  aria-hidden
                  className={cn(
                    "grid h-3.5 w-3.5 place-items-center rounded-full border",
                    on ? "border-primary" : "border-muted-foreground/60",
                  )}
                >
                  {on && <span className="h-1.5 w-1.5 rounded-full bg-primary" />}
                </span>
                {tile.label}
              </span>
              <span className="text-xs text-muted-foreground">{tile.hint}</span>
            </>
          );
          const className = cn(
            "flex flex-col gap-1 rounded-md border p-3 text-left transition",
            on ? "border-primary bg-primary/10" : "border-border",
          );
          if (readonly) {
            return (
              <div key={tile.value} className={cn(className, !on && "opacity-60")}>
                {body}
              </div>
            );
          }
          return (
            <button
              key={tile.value}
              type="button"
              role="radio"
              aria-checked={on}
              // A radio group: one tab stop, the arrow keys move and pick.
              tabIndex={on ? 0 : -1}
              ref={(el) => {
                buttons.current[index] = el;
              }}
              onClick={() => onChange(tile.value)}
              onKeyDown={(e) => {
                const step =
                  e.key === "ArrowRight" || e.key === "ArrowDown"
                    ? 1
                    : e.key === "ArrowLeft" || e.key === "ArrowUp"
                      ? -1
                      : 0;
                if (step === 0) return;
                e.preventDefault();
                const next = (index + step + tiles.length) % tiles.length;
                onChange(tiles[next].value);
                buttons.current[next]?.focus();
              }}
              className={cn(className, "cursor-pointer hover:bg-accent/40")}
            >
              {body}
            </button>
          );
        })}
      </div>
    </div>
  );
}

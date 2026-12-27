// The rich-answer layouts (agent-control spec §7), mirroring
// oc8.agent.components: `document`, `status_cards`, `progress_bars`,
// `steps_flow`. Props arrive as Record<string, unknown> off the wire and are
// narrowed here field by field, after the backend's pydantic validation
// already accepted them -- this side trusts nothing it did not check again.
//
// Everything is text: React escapes it. The one markdown field
// (`document.body`) goes through ChatMarkdown, which has no raw-HTML plugin
// and only emits http(s), citation and oc8:// links (and, with no saved
// message to check them against, shows even those as text). A tone is a key
// into a fixed map, never a class name or a colour from the model.

import { useEffect, useState, type ReactNode } from "react";
import { ArrowDown, Check, Copy, Maximize2, X } from "lucide-react";

import { ChatMarkdown } from "@/components/chat-markdown";
import { Cited, inWords } from "@/components/cited";
import { useLang, useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

type Props = { props: Record<string, unknown> };

const FOCUS =
  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2";

function text(v: unknown): string {
  return typeof v === "string" ? v : "";
}

function optText(v: unknown): string | null {
  return typeof v === "string" && v.trim() ? v : null;
}

function num(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function objects(v: unknown): Record<string, unknown>[] {
  if (!Array.isArray(v)) return [];
  return v.filter((x): x is Record<string, unknown> => typeof x === "object" && x !== null);
}

export type Tone = "ok" | "warn" | "info" | "error";

// Fixed classes per tone; the colours are theme tokens (styles.css,
// --tone-*), so light and dark each get theirs.
export const TONES: Record<Tone, { card: string; pill: string }> = {
  ok: {
    card: "bg-[var(--tone-ok-bg)]",
    pill: "text-[var(--tone-ok-fg)] bg-[var(--tone-ok-pill)]",
  },
  warn: {
    card: "bg-[var(--tone-warn-bg)]",
    pill: "text-[var(--tone-warn-fg)] bg-[var(--tone-warn-pill)]",
  },
  info: {
    card: "bg-[var(--tone-info-bg)]",
    pill: "text-[var(--tone-info-fg)] bg-[var(--tone-info-pill)]",
  },
  error: {
    card: "bg-[var(--tone-error-bg)]",
    pill: "text-[var(--tone-error-fg)] bg-[var(--tone-error-pill)]",
  },
};

/** A tone the map knows, else "info" -- an own key only, never a prototype
 *  lookup ("constructor", "__proto__"). */
export function toneOf(v: unknown): Tone {
  return typeof v === "string" && Object.prototype.hasOwnProperty.call(TONES, v)
    ? (v as Tone)
    : "info";
}

function Pill({ tone, children }: { tone: Tone; children: ReactNode }) {
  return (
    <span
      className={cn(
        "inline-block rounded-full px-2.5 py-0.5 text-[0.78em] font-semibold",
        TONES[tone].pill,
      )}
    >
      {children}
    </span>
  );
}

// ------------------------------------------------------------------ document

function useCopy(value: string): [boolean, () => void] {
  const [copied, setCopied] = useState(false);
  function copy() {
    // navigator.clipboard is undefined outside a secure context.
    if (!navigator.clipboard) return;
    navigator.clipboard
      .writeText(value)
      .then(() => {
        setCopied(true);
        setTimeout(() => setCopied(false), 1500);
      })
      .catch(() => undefined);
  }
  return [copied, copy];
}

/** `document`: a titled text to copy or read in full (a prompt, a draft). */
export function DocumentBox({ props }: Props) {
  const t = useT();
  const title = text(props.title);
  const body = text(props.body);
  const [copied, copy] = useCopy(body);
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    if (!expanded) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setExpanded(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [expanded]);

  if (!body) return null;
  const tools = (
    <div className="flex shrink-0 items-center gap-0.5">
      <button
        type="button"
        onClick={copy}
        aria-label={copied ? t("Copied", "Kopiert") : t("Copy document", "Dokument kopieren")}
        title={t("Copy", "Kopieren")}
        className={cn(
          "grid size-9 place-items-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground",
          FOCUS,
        )}
      >
        {copied ? (
          <Check className="size-4" aria-hidden />
        ) : (
          <Copy className="size-4" aria-hidden />
        )}
      </button>
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        aria-label={expanded ? t("Close", "Schließen") : t("Open full view", "Groß anzeigen")}
        title={expanded ? t("Close", "Schließen") : t("Open full view", "Groß anzeigen")}
        className={cn(
          "grid size-9 place-items-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground",
          FOCUS,
        )}
      >
        {expanded ? (
          <X className="size-4" aria-hidden />
        ) : (
          <Maximize2 className="size-4" aria-hidden />
        )}
      </button>
    </div>
  );
  const box = (
    <section
      data-component="document"
      aria-label={inWords(title) || t("Document", "Dokument")}
      className={cn(
        "overflow-hidden rounded-2xl border border-border bg-card",
        expanded && "flex max-h-full w-full max-w-3xl flex-col shadow-2xl",
      )}
    >
      <div className="flex items-center justify-between gap-2 border-b border-border py-1 pl-4 pr-1.5">
        <span className="min-w-0 truncate text-[0.85em] text-muted-foreground">
          <Cited text={title} />
        </span>
        {tools}
      </div>
      <div className={cn("px-4 py-3 sm:px-5", expanded && "min-h-0 overflow-y-auto")}>
        <ChatMarkdown text={body} reading />
      </div>
    </section>
  );
  if (!expanded) return box;
  return (
    <>
      {/* Its place in the answer is kept while it is open in full. */}
      <div className="h-12 rounded-2xl border border-dashed border-border" aria-hidden />
      <div
        role="dialog"
        aria-modal="true"
        aria-label={inWords(title) || t("Document", "Dokument")}
        className="fixed inset-0 z-50 flex items-start justify-center bg-background/80 p-3 backdrop-blur-sm sm:p-8"
        onClick={(e) => {
          if (e.target === e.currentTarget) setExpanded(false);
        }}
      >
        {box}
      </div>
    </>
  );
}

// -------------------------------------------------------------- status cards

/** `status_cards`: two to four outcomes side by side, tinted by tone. */
export function StatusCards({ props }: Props) {
  const title = optText(props.title);
  const cards = objects(props.cards)
    .filter((c) => typeof c.title === "string")
    .slice(0, 4);
  if (cards.length === 0) return null;
  return (
    <section data-component="status_cards" className="space-y-2">
      {title && (
        <div className="text-sm font-semibold">
          <Cited text={title} />
        </div>
      )}
      <div className={cn("grid gap-2.5", cards.length > 1 && "sm:grid-cols-2")}>
        {cards.map((card, i) => {
          const tone = toneOf(card.tone);
          const label = optText(card.label);
          const subtitle = optText(card.subtitle);
          const items = objects(card.items).filter((it) => typeof it.title === "string");
          return (
            <div
              key={i}
              data-tone={tone}
              className={cn("rounded-2xl px-4 py-3.5 text-sm", TONES[tone].card)}
            >
              {label && (
                <div className="mb-1.5">
                  <Pill tone={tone}>{inWords(label)}</Pill>
                </div>
              )}
              <div className="font-semibold">
                <Cited text={text(card.title)} />
              </div>
              {subtitle && (
                <div className="mt-0.5 text-muted-foreground">
                  <Cited text={subtitle} />
                </div>
              )}
              {items.map((it, k) => (
                <div key={k} className="mt-3 border-t border-foreground/10 pt-3">
                  <div className="font-semibold">
                    <Cited text={text(it.title)} />
                  </div>
                  {optText(it.subtitle) && (
                    <div className="mt-0.5 text-muted-foreground">
                      <Cited text={text(it.subtitle)} />
                    </div>
                  )}
                </div>
              ))}
            </div>
          );
        })}
      </div>
    </section>
  );
}

// ------------------------------------------------------------- progress bars

/** `progress_bars`: labelled bars on one scale, with an optional total. */
export function ProgressBars({ props }: Props) {
  const { lang } = useLang();
  const fmt = new Intl.NumberFormat(lang === "de" ? "de-DE" : "en-US", {
    maximumFractionDigits: 2,
  });
  const title = optText(props.title);
  const unit = optText(props.unit);
  const caption = optText(props.caption);
  const totalLabel = optText(props.total_label);
  const rows = objects(props.rows)
    .map((r) => ({ label: text(r.label), value: num(r.value), display: optText(r.display) }))
    .filter((r): r is { label: string; value: number; display: string | null } => {
      return r.value !== null && r.value >= 0;
    });
  if (rows.length === 0) return null;
  const given = num(props.max);
  const scale = given && given > 0 ? given : Math.max(...rows.map((r) => r.value), 0);
  const shown = (v: number) => (unit ? `${fmt.format(v)} ${unit}` : fmt.format(v));
  const total = rows.reduce((sum, r) => sum + r.value, 0);
  return (
    <section
      data-component="progress_bars"
      className="rounded-2xl border border-border bg-card px-4 py-3.5 text-sm sm:px-5"
    >
      {title && (
        <div className="mb-1 text-base font-semibold">
          <Cited text={title} />
        </div>
      )}
      <ul className="space-y-2.5">
        {rows.map((r, i) => {
          const pct = scale > 0 ? Math.min(100, (r.value / scale) * 100) : 0;
          return (
            <li key={i}>
              <div className="flex items-baseline justify-between gap-3">
                <span className="min-w-0 truncate">
                  <Cited text={r.label} />
                </span>
                <span className="shrink-0 tabular-nums text-muted-foreground">
                  {r.display ? <Cited text={r.display} /> : shown(r.value)}
                </span>
              </div>
              <div
                role="progressbar"
                aria-label={inWords(r.label)}
                aria-valuemin={0}
                aria-valuemax={scale}
                aria-valuenow={r.value}
                className="mt-1.5 h-[7px] overflow-hidden rounded-full bg-muted"
              >
                <div
                  className="h-full rounded-full bg-primary"
                  style={{ width: `${pct.toFixed(1)}%` }}
                />
              </div>
            </li>
          );
        })}
      </ul>
      {totalLabel && (
        <div
          data-testid="progress-total"
          className="mt-3.5 flex items-baseline justify-between gap-3 border-t border-border pt-3"
        >
          <span className="font-medium">{totalLabel}</span>
          <span className="text-xl font-semibold tabular-nums text-[var(--tone-ok-fg)]">
            {shown(total)}
          </span>
        </div>
      )}
      {caption && (
        <p className="mt-2 text-xs text-muted-foreground">
          <Cited text={caption} />
        </p>
      )}
    </section>
  );
}

/** The connector from one box to the row of boxes below it: an arrow for a
 *  single child, a bracket fanning out to each for several. The bracket
 *  reaches the middle of the outermost columns. */
export function FanConnector({ count }: { count: number }) {
  if (count <= 1)
    return (
      <div className="flex justify-center py-1 text-muted-foreground" aria-hidden>
        <ArrowDown className="size-4" />
      </div>
    );
  const edge = `${50 / count}%`;
  return (
    <div className="relative h-5" aria-hidden>
      <span className="absolute left-1/2 top-0 h-2.5 w-px bg-muted-foreground/50" />
      <span
        className="absolute top-2.5 h-px bg-muted-foreground/50"
        style={{ left: edge, right: edge }}
      />
      {Array.from({ length: count }, (_, i) => (
        <span
          key={i}
          className="absolute top-2.5 h-2.5 w-px bg-muted-foreground/50"
          style={{ left: `${((i + 0.5) / count) * 100}%` }}
        />
      ))}
    </div>
  );
}

// ---------------------------------------------------------------- steps flow

function FlowArrow() {
  return (
    <div className="flex justify-center py-1 text-muted-foreground" aria-hidden>
      <ArrowDown className="size-4" />
    </div>
  );
}

/** `steps_flow`: steps in order joined by arrows, optionally ending in
 *  tinted branches side by side. */
export function StepsFlow({ props }: Props) {
  const t = useT();
  const title = optText(props.title);
  const steps = objects(props.steps).filter((s) => typeof s.title === "string");
  const branches = objects(props.branches)
    .filter((b) => typeof b.title === "string")
    .slice(0, 4);
  if (steps.length === 0) return null;
  return (
    <section
      data-component="steps_flow"
      aria-label={title ? inWords(title) : t("Steps", "Ablauf")}
      className="rounded-2xl border border-border bg-card p-3 text-sm sm:p-4"
    >
      {title && (
        <div className="mb-2 text-base font-semibold">
          <Cited text={title} />
        </div>
      )}
      <ol className="list-none p-0">
        {steps.map((s, i) => (
          <li key={i}>
            {i > 0 && <FlowArrow />}
            <div className="rounded-xl border border-border bg-background/50 px-4 py-2.5 text-center">
              <div className="font-semibold">
                <Cited text={text(s.title)} />
              </div>
              {optText(s.detail) && (
                <div className="mt-0.5 text-muted-foreground">
                  <Cited text={text(s.detail)} />
                </div>
              )}
            </div>
          </li>
        ))}
      </ol>
      {branches.length > 0 && (
        <>
          <div className="hidden sm:block">
            <FanConnector count={branches.length} />
          </div>
          <div className="sm:hidden">
            <FanConnector count={1} />
          </div>
          <div
            className="grid gap-2.5 sm:auto-cols-fr sm:grid-flow-col"
            role="list"
            aria-label={t("Outcomes", "Ausgänge")}
          >
            {branches.map((b, i) => {
              const tone = toneOf(b.tone);
              return (
                <div
                  key={i}
                  role="listitem"
                  data-tone={tone}
                  className={cn("rounded-xl px-4 py-3", TONES[tone].card)}
                >
                  {optText(b.label) && (
                    <div className="mb-1.5">
                      <Pill tone={tone}>{inWords(text(b.label))}</Pill>
                    </div>
                  )}
                  <div className="font-semibold">
                    <Cited text={text(b.title)} />
                  </div>
                  {optText(b.detail) && (
                    <div className="mt-0.5 text-muted-foreground">
                      <Cited text={text(b.detail)} />
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </>
      )}
    </section>
  );
}

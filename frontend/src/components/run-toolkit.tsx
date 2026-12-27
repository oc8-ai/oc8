// The shared display toolkit (agent-control spec §7, follow-up): the general
// layouts an agent or the Copilot renders with `render_component`, in the
// chat and in an agent's Live tab alike. Mirrors oc8.agent.components.
//
// The same rules as run-rich-components.tsx: props are narrowed again here,
// field by field; every text is React text; markdown goes through
// ChatMarkdown (no raw HTML, links checked or shown as text); a tone, a
// format or an alignment is an own-key lookup in a fixed map, never a class
// name from the model; a link is built from an oc8 object (kind + id) by
// `objectHref`, never taken as a URL; an image is a file of oc8's own, fetched
// with the token, or an https URL loaded only when the person asks.

import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  ArrowDownRight,
  ArrowUpRight,
  Ban,
  Check,
  ChevronDown,
  Circle,
  Image as ImageIcon,
  Minus,
  ThumbsDown,
  ThumbsUp,
} from "lucide-react";

import { ChatMarkdown } from "@/components/chat-markdown";
import { Cited, inWords } from "@/components/cited";
import { objectHref } from "@/components/conversation/object-links";
import { FanConnector, TONES, toneOf, type Tone } from "@/components/run-rich-components";
import { downloadFileAttachment } from "@/lib/api";
import { useLang, useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

type Props = { props: Record<string, unknown> };

const FOCUS =
  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2";
const CARD = "rounded-2xl border border-border bg-card text-sm";

export function text(v: unknown): string {
  return typeof v === "string" ? v : typeof v === "number" && Number.isFinite(v) ? String(v) : "";
}

export function optText(v: unknown): string | null {
  const s = text(v);
  return s.trim() ? s : null;
}

export function objects(v: unknown): Record<string, unknown>[] {
  if (!Array.isArray(v)) return [];
  return v.filter(
    (x): x is Record<string, unknown> => typeof x === "object" && x !== null && !Array.isArray(x),
  );
}

function texts(v: unknown, max: number): string[] {
  return Array.isArray(v) ? v.map(text).filter(Boolean).slice(0, max) : [];
}

function own<M extends object>(map: M, v: unknown, fallback: keyof M & string): keyof M & string {
  return typeof v === "string" && Object.prototype.hasOwnProperty.call(map, v)
    ? (v as keyof M & string)
    : fallback;
}

function Title({ children }: { children: string }) {
  return (
    <div className="mb-2 text-base font-semibold">
      <Cited text={children} />
    </div>
  );
}

/** Markdown in a component, at the chat's reading scale. */
function Md({ text: md, className }: { text: string; className?: string }) {
  return <ChatMarkdown text={md} reading className={className} />;
}

// --------------------------------------------------------- nested components

/** How a tab or an accordion section draws the one layout it holds. Set by
 *  RunComponents (run-record-card.tsx), so this file needs no import of the
 *  registry; without it a nested layout is shown as plain text. */
export const NestedRenderer = createContext<
  ((componentKey: string, props: Record<string, unknown>) => ReactNode) | null
>(null);

function Nested({ value }: { value: unknown }) {
  const render = useContext(NestedRenderer);
  if (typeof value !== "object" || value === null) return null;
  const c = value as Record<string, unknown>;
  const key = text(c.component_key);
  const props =
    typeof c.props === "object" && c.props !== null ? (c.props as Record<string, unknown>) : {};
  // Two levels at most, as the backend enforces.
  if (key === "tabs" || key === "accordion")
    return <PlainFallback componentKey={key} props={props} />;
  return render ? <>{render(key, props)}</> : <PlainFallback componentKey={key} props={props} />;
}

// ------------------------------------------------------------------ fallback

/** What a layout this page does not know (a newer server), or one whose
 *  props it cannot read, shows instead: its text fields, as text. */
export function PlainFallback({
  componentKey,
  props,
}: {
  componentKey: string;
  props: Record<string, unknown>;
}) {
  const lines: [string, string][] = [];
  const walk = (v: unknown, label: string, depth: number) => {
    if (lines.length >= 20 || depth > 3) return;
    if (typeof v === "string" || (typeof v === "number" && Number.isFinite(v))) {
      const s = inWords(String(v).trim());
      if (s) lines.push([label, s.length > 300 ? `${s.slice(0, 299)}…` : s]);
    } else if (Array.isArray(v)) {
      v.slice(0, 10).forEach((x) => walk(x, label, depth + 1));
    } else if (typeof v === "object" && v !== null) {
      for (const [k, x] of Object.entries(v)) walk(x, k, depth + 1);
    }
  };
  walk(props, "", 0);
  return (
    <section data-component="fallback" data-key={componentKey} className={cn(CARD, "px-4 py-3")}>
      {lines.length === 0 ? (
        <span className="text-muted-foreground">—</span>
      ) : (
        <dl className="space-y-1">
          {lines.map(([k, v], i) => (
            <div key={i} className="flex gap-2">
              {k && <dt className="shrink-0 text-muted-foreground">{k}:</dt>}
              <dd className="min-w-0 [overflow-wrap:anywhere]">
                <Cited text={v} />
              </dd>
            </div>
          ))}
        </dl>
      )}
    </section>
  );
}

// ------------------------------------------------------------------- callout

const CALLOUT: Record<string, Tone> = {
  info: "info",
  success: "ok",
  warning: "warn",
  error: "error",
};

export function Callout({ props }: Props) {
  const body = optText(props.body);
  if (!body) return null;
  const tone = CALLOUT[own(CALLOUT, props.tone, "info")];
  const title = optText(props.title);
  const edge: Record<Tone, string> = {
    ok: "border-l-[var(--tone-ok-fg)]",
    warn: "border-l-[var(--tone-warn-fg)]",
    info: "border-l-[var(--tone-info-fg)]",
    error: "border-l-[var(--tone-error-fg)]",
  };
  return (
    <section
      data-component="callout"
      data-tone={tone}
      role="note"
      className={cn("rounded-xl border-l-4 px-4 py-3 text-sm", TONES[tone].card, edge[tone])}
    >
      {title && (
        <div className="mb-1 font-semibold">
          <Cited text={title} />
        </div>
      )}
      <Md text={body} />
    </section>
  );
}

// ------------------------------------------------------- key/value and tiles

function Pairs({ items }: { items: Record<string, unknown>[] }) {
  return (
    <dl className="divide-y divide-border">
      {items.map((it, i) => (
        <div key={i} className="flex flex-wrap justify-between gap-x-4 gap-y-0.5 py-2">
          <dt className="text-muted-foreground">
            <Cited text={text(it.label)} />
          </dt>
          <dd className="min-w-0 text-right font-medium [overflow-wrap:anywhere]">
            <Cited text={text(it.value)} />
          </dd>
        </div>
      ))}
    </dl>
  );
}

const isPair = (it: Record<string, unknown>) => typeof it.label === "string";

export function KeyValue({ props }: Props) {
  const title = optText(props.title);
  const items = objects(props.items).filter(isPair).slice(0, 40);
  const groups = objects(props.groups)
    .map((g) => ({ title: optText(g.title), items: objects(g.items).filter(isPair).slice(0, 30) }))
    .filter((g) => g.items.length > 0)
    .slice(0, 8);
  if (items.length === 0 && groups.length === 0) return null;
  return (
    <section data-component="key_value" className={cn(CARD, "px-4 py-3")}>
      {title && <Title>{title}</Title>}
      {items.length > 0 && <Pairs items={items} />}
      {groups.map((g, i) => (
        <div key={i} className={cn((i > 0 || items.length > 0) && "mt-3")}>
          {g.title && (
            <div className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              <Cited text={g.title} />
            </div>
          )}
          <Pairs items={g.items} />
        </div>
      ))}
    </section>
  );
}

/** The arrow: the delta's own sign ("+12 %" up, "−8" down, "±0" or "0" flat). */
const DIRECTION = {
  up: ArrowUpRight,
  down: ArrowDownRight,
  flat: Minus,
};

export function deltaDirection(delta: string): keyof typeof DIRECTION {
  const s = delta.trim();
  if (/^±/.test(s) || /^[+\-−–]?\s*0+(?:[.,]0+)?(?![.,]?\d)/.test(s)) return "flat";
  if (/^\+/.test(s)) return "up";
  if (/^[-−–]/.test(s)) return "down";
  return "flat";
}

/** The colour: whether the change is good or bad, which only the sender
 *  knows (fewer open tickets is down, and good). `trend` is read as the
 *  colour when `tone` is missing: up good, down bad. */
const TILE_TONE = {
  good: "text-[var(--tone-ok-fg)]",
  bad: "text-[var(--tone-error-fg)]",
  neutral: "text-muted-foreground",
};

export function tileTone(tile: Record<string, unknown>): keyof typeof TILE_TONE {
  if (Object.prototype.hasOwnProperty.call(tile, "tone"))
    return own(TILE_TONE, tile.tone, "neutral");
  return tile.trend === "up" ? "good" : tile.trend === "down" ? "bad" : "neutral";
}

export function StatTiles({ props }: Props) {
  const title = optText(props.title);
  const tiles = objects(props.tiles)
    .filter((t) => typeof t.label === "string")
    .slice(0, 8);
  if (tiles.length === 0) return null;
  return (
    <section data-component="stat_tiles">
      {title && <Title>{title}</Title>}
      <div className="grid grid-cols-2 gap-2.5 @container sm:grid-cols-[repeat(auto-fill,minmax(10rem,1fr))]">
        {tiles.map((tile, i) => {
          const delta = optText(tile.delta);
          const direction = delta ? deltaDirection(delta) : "flat";
          const tone = tileTone(tile);
          const Arrow = DIRECTION[direction];
          return (
            <div key={i} className={cn(CARD, "px-4 py-3")}>
              <div className="truncate text-xs text-muted-foreground">
                <Cited text={text(tile.label)} />
              </div>
              <div className="mt-1 text-2xl font-semibold tabular-nums leading-tight [overflow-wrap:anywhere]">
                <Cited text={text(tile.value)} />
              </div>
              {delta && (
                <div
                  data-direction={direction}
                  data-tone={tone}
                  className={cn(
                    "mt-1 inline-flex items-center gap-0.5 text-xs font-medium",
                    TILE_TONE[tone],
                  )}
                >
                  <Arrow className="size-3.5" aria-hidden />
                  <Cited text={delta} />
                </div>
              )}
              {optText(tile.hint) && (
                <div className="mt-1 text-xs text-muted-foreground">
                  <Cited text={text(tile.hint)} />
                </div>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
}

// ----------------------------------------------------------------- checklist

const CHECK = {
  done: { icon: Check, cls: "bg-[var(--tone-ok-pill)] text-[var(--tone-ok-fg)]" },
  open: { icon: Circle, cls: "text-muted-foreground" },
  blocked: { icon: Ban, cls: "bg-[var(--tone-error-pill)] text-[var(--tone-error-fg)]" },
};

export function Checklist({ props }: Props) {
  const t = useT();
  const title = optText(props.title);
  const items = objects(props.items)
    .filter((it) => typeof it.text === "string")
    .slice(0, 50);
  if (items.length === 0) return null;
  const done = items.filter((it) => it.state === "done").length;
  const label = {
    done: t("done", "erledigt"),
    open: t("open", "offen"),
    blocked: t("blocked", "blockiert"),
  };
  return (
    <section data-component="checklist" className={cn(CARD, "px-4 py-3")}>
      <div className="mb-1 flex items-baseline justify-between gap-3">
        {title ? (
          <div className="text-base font-semibold">
            <Cited text={title} />
          </div>
        ) : (
          <span />
        )}
        <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
          {done}/{items.length}
        </span>
      </div>
      <ul className="divide-y divide-border">
        {items.map((it, i) => {
          const state = own(CHECK, it.state, "open");
          const Icon = CHECK[state].icon;
          return (
            <li key={i} data-state={state} className="flex gap-2.5 py-2">
              <span
                className={cn(
                  "mt-0.5 grid size-5 shrink-0 place-items-center rounded-full",
                  CHECK[state].cls,
                )}
                aria-label={label[state]}
                role="img"
              >
                <Icon className="size-3.5" aria-hidden />
              </span>
              <div className="min-w-0">
                <div className={cn(state === "done" && "text-muted-foreground line-through")}>
                  <Cited text={text(it.text)} />
                </div>
                {optText(it.note) && (
                  <div className="text-xs text-muted-foreground">
                    <Cited text={text(it.note)} />
                  </div>
                )}
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

// ------------------------------------------------------------------ timeline

const DOT: Record<Tone, string> = {
  ok: "bg-[var(--tone-ok-fg)]",
  warn: "bg-[var(--tone-warn-fg)]",
  info: "bg-[var(--tone-info-fg)]",
  error: "bg-[var(--tone-error-fg)]",
};

export function Timeline({ props }: Props) {
  const title = optText(props.title);
  const events = objects(props.events)
    .filter((e) => typeof e.title === "string")
    .slice(0, 40);
  if (events.length === 0) return null;
  return (
    <section data-component="timeline" className={cn(CARD, "px-4 py-3")}>
      {title && <Title>{title}</Title>}
      <ol className="relative ml-1.5 border-l border-border">
        {events.map((e, i) => {
          const tone = toneOf(e.tone);
          return (
            <li key={i} data-tone={tone} className="relative pb-3 pl-4 last:pb-0">
              <span
                className={cn(
                  "absolute -left-[5px] top-1.5 size-2.5 rounded-full ring-2 ring-card",
                  DOT[tone],
                )}
                aria-hidden
              />
              <div className="text-xs tabular-nums text-muted-foreground">
                <Cited text={text(e.date)} />
              </div>
              <div className="font-medium">
                <Cited text={text(e.title)} />
              </div>
              {optText(e.detail) && (
                <div className="text-muted-foreground">
                  <Cited text={text(e.detail)} />
                </div>
              )}
            </li>
          );
        })}
      </ol>
    </section>
  );
}

// ---------------------------------------------------------------- comparison

export function Comparison({ props }: Props) {
  const t = useT();
  const title = optText(props.title);
  const options = objects(props.options)
    .filter((o) => typeof o.name === "string")
    .slice(0, 4);
  if (options.length === 0) return null;
  return (
    <section data-component="comparison">
      {title && <Title>{title}</Title>}
      <div
        className={cn(
          "grid gap-2.5",
          options.length > 1 && "sm:grid-cols-2",
          options.length > 2 && "lg:grid-cols-3",
        )}
      >
        {options.map((o, i) => {
          const picked = o.recommended === true;
          return (
            <div
              key={i}
              data-recommended={picked || undefined}
              className={cn(
                CARD,
                "px-4 py-3",
                picked && "border-primary/60 ring-1 ring-primary/40",
              )}
            >
              <div className="flex items-start justify-between gap-2">
                <div className="font-semibold">
                  <Cited text={text(o.name)} />
                </div>
                {picked && (
                  <span className="shrink-0 rounded-full bg-[var(--tone-info-pill)] px-2 py-0.5 text-[0.75em] font-semibold text-[var(--tone-info-fg)]">
                    {t("Recommended", "Empfohlen")}
                  </span>
                )}
              </div>
              {optText(o.summary) && (
                <div className="mt-0.5 text-muted-foreground">
                  <Cited text={text(o.summary)} />
                </div>
              )}
              <ul className="mt-2 space-y-1">
                {texts(o.pros, 8).map((p, k) => (
                  <li key={`p${k}`} className="flex gap-1.5">
                    <ThumbsUp
                      className="mt-0.5 size-3.5 shrink-0 text-[var(--tone-ok-fg)]"
                      aria-label={t("Pro", "Pro")}
                    />
                    <span>
                      <Cited text={p} />
                    </span>
                  </li>
                ))}
                {texts(o.cons, 8).map((c, k) => (
                  <li key={`c${k}`} className="flex gap-1.5">
                    <ThumbsDown
                      className="mt-0.5 size-3.5 shrink-0 text-[var(--tone-error-fg)]"
                      aria-label={t("Con", "Contra")}
                    />
                    <span>
                      <Cited text={c} />
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          );
        })}
      </div>
    </section>
  );
}

// ---------------------------------------------------------------- cards grid

export function CardsGrid({ props }: Props) {
  const title = optText(props.title);
  const cards = objects(props.cards)
    .filter((c) => typeof c.title === "string")
    .slice(0, 12);
  if (cards.length === 0) return null;
  return (
    <section data-component="cards_grid">
      {title && <Title>{title}</Title>}
      <div className="grid gap-2.5 sm:grid-cols-[repeat(auto-fill,minmax(14rem,1fr))]">
        {cards.map((c, i) => {
          const link =
            typeof c.link === "object" && c.link !== null
              ? (c.link as Record<string, unknown>)
              : null;
          const id = link ? text(link.id) : "";
          const href = link && /^[A-Za-z0-9-]+$/.test(id) ? objectHref(text(link.kind), id) : null;
          const body = optText(c.body);
          return (
            <div key={i} className={cn(CARD, "flex flex-col px-4 py-3")}>
              <div className="font-semibold">
                <Cited text={text(c.title)} />
              </div>
              {optText(c.subtitle) && (
                <div className="text-muted-foreground">
                  <Cited text={text(c.subtitle)} />
                </div>
              )}
              {texts(c.badges, 6).length > 0 && (
                <div className="mt-1.5 flex flex-wrap gap-1">
                  {texts(c.badges, 6).map((b, k) => (
                    <span
                      key={k}
                      className="rounded-full bg-muted px-2 py-0.5 text-[0.75em] font-medium"
                    >
                      {inWords(b).slice(0, 40)}
                    </span>
                  ))}
                </div>
              )}
              {body && <Md text={body} className="mt-2 text-[0.95em]" />}
              {href && (
                <a
                  href={href}
                  className={cn(
                    "mt-2 self-start text-xs font-medium text-primary underline",
                    FOCUS,
                  )}
                >
                  {inWords(optText(link?.label) ?? text(c.title))}
                </a>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
}

// ------------------------------------------------------- tabs and accordion

function sectionsOf(props: Record<string, unknown>) {
  return objects(props.sections)
    .filter((s) => typeof s.title === "string")
    .slice(0, 8);
}

function SectionBody({ section }: { section: Record<string, unknown> }) {
  const body = optText(section.body);
  return (
    <div className="space-y-2">
      {body && <Md text={body} />}
      {section.component ? <Nested value={section.component} /> : null}
    </div>
  );
}

export function Tabs({ props }: Props) {
  const title = optText(props.title);
  const sections = sectionsOf(props);
  const [active, setActive] = useState(0);
  if (sections.length === 0) return null;
  const current = Math.min(active, sections.length - 1);
  return (
    <section data-component="tabs" className={cn(CARD, "overflow-hidden")}>
      {title && (
        <div className="px-4 pt-3 text-base font-semibold">
          <Cited text={title} />
        </div>
      )}
      <div role="tablist" className="flex gap-1 overflow-x-auto border-b border-border px-2 pt-2">
        {sections.map((s, i) => (
          <button
            key={i}
            type="button"
            role="tab"
            aria-selected={i === current}
            onClick={() => setActive(i)}
            onKeyDown={(e) => {
              if (e.key === "ArrowRight") setActive((i + 1) % sections.length);
              if (e.key === "ArrowLeft") setActive((i - 1 + sections.length) % sections.length);
            }}
            className={cn(
              "min-h-9 shrink-0 rounded-t-md border-b-2 px-3 text-sm",
              i === current
                ? "border-primary font-semibold"
                : "border-transparent text-muted-foreground hover:text-foreground",
              FOCUS,
            )}
          >
            {inWords(text(s.title))}
          </button>
        ))}
      </div>
      <div role="tabpanel" className="px-4 py-3">
        <SectionBody section={sections[current]} />
      </div>
    </section>
  );
}

export function Accordion({ props }: Props) {
  const title = optText(props.title);
  const sections = sectionsOf(props);
  if (sections.length === 0) return null;
  return (
    <section data-component="accordion" className={cn(CARD, "overflow-hidden")}>
      {title && (
        <div className="px-4 pt-3 text-base font-semibold">
          <Cited text={title} />
        </div>
      )}
      <div className="divide-y divide-border">
        {sections.map((s, i) => (
          <details key={i} className="group">
            <summary
              className={cn(
                "flex min-h-11 cursor-pointer list-none items-center justify-between gap-2 px-4 font-medium [&::-webkit-details-marker]:hidden",
                FOCUS,
              )}
            >
              {inWords(text(s.title))}
              <ChevronDown
                className="size-4 shrink-0 text-muted-foreground transition-transform group-open:rotate-180"
                aria-hidden
              />
            </summary>
            <div className="px-4 pb-3">
              <SectionBody section={s} />
            </div>
          </details>
        ))}
      </div>
    </section>
  );
}

// -------------------------------------------------------------- code and diff

/** A fence longer than any run of backticks inside the code, so the code
 *  can never close it. */
function fenced(code: string, language: string): string {
  const longest = Math.max(2, ...[...code.matchAll(/`+/g)].map((m) => m[0].length));
  const fence = "`".repeat(longest + 1);
  return `${fence}${language}\n${code}\n${fence}`;
}

export function CodeBlockComponent({ props }: Props) {
  const code = text(props.code);
  if (!code) return null;
  const language = /^[\w+#.-]{0,30}$/.test(text(props.language)) ? text(props.language) : "";
  const filename = optText(props.filename);
  return (
    <section data-component="code" className="space-y-1">
      {filename && <div className="font-mono text-xs text-muted-foreground">{filename}</div>}
      <Md text={fenced(code, language)} />
    </section>
  );
}

type DiffLine = { kind: "same" | "add" | "del" | "hunk"; text: string };

const MAX_DIFF_LINES = 400;

/** A line diff of `before` against `after` (longest common subsequence). */
export function lineDiff(before: string, after: string): DiffLine[] {
  const a = before.split("\n").slice(0, MAX_DIFF_LINES);
  const b = after.split("\n").slice(0, MAX_DIFF_LINES);
  const dp: number[][] = Array.from({ length: a.length + 1 }, () =>
    new Array(b.length + 1).fill(0),
  );
  for (let i = a.length - 1; i >= 0; i--)
    for (let j = b.length - 1; j >= 0; j--)
      dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) {
      out.push({ kind: "same", text: a[i] });
      i++;
      j++;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) out.push({ kind: "del", text: a[i++] });
    else out.push({ kind: "add", text: b[j++] });
  }
  while (i < a.length) out.push({ kind: "del", text: a[i++] });
  while (j < b.length) out.push({ kind: "add", text: b[j++] });
  return out;
}

function patchLines(patch: string): DiffLine[] {
  return patch
    .split("\n")
    .slice(0, MAX_DIFF_LINES * 2)
    .map((line) =>
      line.startsWith("@@")
        ? { kind: "hunk", text: line }
        : line.startsWith("+") && !line.startsWith("+++")
          ? { kind: "add", text: line.slice(1) }
          : line.startsWith("-") && !line.startsWith("---")
            ? { kind: "del", text: line.slice(1) }
            : { kind: "same", text: line.replace(/^ /, "") },
    );
}

const DIFF_CLS: Record<DiffLine["kind"], string> = {
  same: "",
  add: "bg-[var(--tone-ok-bg)] text-[var(--tone-ok-fg)]",
  del: "bg-[var(--tone-error-bg)] text-[var(--tone-error-fg)]",
  hunk: "text-muted-foreground",
};
const DIFF_SIGN: Record<DiffLine["kind"], string> = { same: " ", add: "+", del: "−", hunk: "" };

export function Diff({ props }: Props) {
  const t = useT();
  const patch = optText(props.patch);
  const before = typeof props.before === "string" ? props.before : null;
  const after = typeof props.after === "string" ? props.after : null;
  const lines = useMemo(
    () =>
      patch ? patchLines(patch) : before !== null && after !== null ? lineDiff(before, after) : [],
    [patch, before, after],
  );
  if (lines.length === 0) return null;
  const added = lines.filter((l) => l.kind === "add").length;
  const removed = lines.filter((l) => l.kind === "del").length;
  return (
    <section data-component="diff" className={cn(CARD, "overflow-hidden")}>
      <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-2 text-xs">
        <span className="min-w-0 truncate font-mono text-muted-foreground">
          {optText(props.filename) ?? t("Change", "Änderung")}
        </span>
        <span className="shrink-0 tabular-nums">
          <span className="text-[var(--tone-ok-fg)]">+{added}</span>{" "}
          <span className="text-[var(--tone-error-fg)]">−{removed}</span>
        </span>
      </div>
      <pre className="overflow-x-auto py-1 font-mono text-xs leading-relaxed">
        {lines.map((l, i) => (
          <div key={i} data-line={l.kind} className={cn("px-3", DIFF_CLS[l.kind])}>
            <span className="mr-2 inline-block w-3 select-none text-center opacity-70">
              {DIFF_SIGN[l.kind]}
            </span>
            {l.text || " "}
          </div>
        ))}
      </pre>
    </section>
  );
}

// --------------------------------------------------------------------- pie

export const PALETTE = [
  "var(--chart-1)",
  "var(--chart-2)",
  "var(--chart-3)",
  "var(--chart-5)",
  "var(--chart-4)",
  "#06b6d4",
  "#a3a3a3",
];

export function PieChart({ props }: Props) {
  const { lang } = useLang();
  const fmt = new Intl.NumberFormat(lang === "de" ? "de-DE" : "en-US", {
    maximumFractionDigits: 2,
  });
  const title = optText(props.title);
  const labels = Array.isArray(props.labels) ? props.labels.map(text) : [];
  const values = Array.isArray(props.values) ? props.values : [];
  const slices = labels
    .map((label, i) => ({
      label,
      value: typeof values[i] === "number" && values[i] > 0 ? (values[i] as number) : 0,
    }))
    .slice(0, 12);
  const total = slices.reduce((s, x) => s + x.value, 0);
  if (slices.length === 0 || total <= 0) return null;
  const donut = props.donut === true;
  const R = 50;
  let angle = -Math.PI / 2;
  const arcs = slices.map((s, i) => {
    const sweep = (s.value / total) * Math.PI * 2;
    const start = angle;
    angle += sweep;
    const large = sweep > Math.PI ? 1 : 0;
    const p = (a: number) => `${60 + R * Math.cos(a)} ${60 + R * Math.sin(a)}`;
    const d =
      sweep >= Math.PI * 2 - 1e-6
        ? `M 60 ${60 - R} A ${R} ${R} 0 1 1 59.99 ${60 - R} Z`
        : `M 60 60 L ${p(start)} A ${R} ${R} 0 ${large} 1 ${p(angle)} Z`;
    return (
      <path
        key={i}
        d={d}
        fill={PALETTE[i % PALETTE.length]}
        stroke="var(--card)"
        strokeWidth={1.5}
      />
    );
  });
  return (
    <section data-component="pie_chart" className={cn(CARD, "px-4 py-3")}>
      {title && <Title>{title}</Title>}
      <div className="flex flex-wrap items-center gap-4">
        <svg
          viewBox="0 0 120 120"
          className="size-32 shrink-0"
          role="img"
          aria-label={title ? inWords(title) : undefined}
        >
          {arcs}
          {donut && (
            <>
              <circle cx={60} cy={60} r={30} fill="var(--card)" />
              <text
                x={60}
                y={64}
                textAnchor="middle"
                fontSize={12}
                fontWeight={600}
                fill="var(--foreground)"
              >
                {fmt.format(total)}
              </text>
            </>
          )}
        </svg>
        <ul className="min-w-0 flex-1 space-y-1">
          {slices.map((s, i) => (
            <li key={i} className="flex items-center gap-2">
              <span
                className="size-2.5 shrink-0 rounded-full"
                style={{ backgroundColor: PALETTE[i % PALETTE.length] }}
              />
              <span className="min-w-0 flex-1 truncate">
                <Cited text={s.label} />
              </span>
              <span className="shrink-0 tabular-nums text-muted-foreground">
                {fmt.format(s.value)} · {Math.round((s.value / total) * 100)} %
              </span>
            </li>
          ))}
        </ul>
      </div>
    </section>
  );
}

// ------------------------------------------------------- quote, divider, image

export function Quote({ props }: Props) {
  const body = optText(props.text);
  if (!body) return null;
  return (
    <figure data-component="quote" className="border-l-4 border-primary/60 py-1 pl-4">
      <blockquote className="text-[1.05em] italic leading-relaxed">
        <Cited text={body} />
      </blockquote>
      {optText(props.source) && (
        <figcaption className="mt-1 text-sm text-muted-foreground">
          — <Cited text={text(props.source)} />
        </figcaption>
      )}
    </figure>
  );
}

export function Divider({ props }: Props) {
  const label = optText(props.label);
  return (
    <div data-component="divider" role="separator" className="flex items-center gap-3 py-1">
      <span className="h-px flex-1 bg-border" />
      {label && (
        <span className="text-xs uppercase tracking-wide text-muted-foreground">
          <Cited text={label} />
        </span>
      )}
      {label && <span className="h-px flex-1 bg-border" />}
    </div>
  );
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function FileImage({ fileId, alt }: { fileId: string; alt: string }) {
  const t = useT();
  const { data, isError } = useQuery({
    queryKey: ["component-image", fileId],
    queryFn: () => downloadFileAttachment(fileId),
    staleTime: Infinity,
    retry: false,
  });
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    // Only an image is shown; any other file stays a note.
    if (!data || !data.type.startsWith("image/") || data.type.includes("svg")) return;
    const next = URL.createObjectURL(data);
    setUrl(next);
    return () => URL.revokeObjectURL(next);
  }, [data]);
  if (isError || (data && !url))
    return (
      <div className="text-xs text-muted-foreground">
        {t("Image not available.", "Bild nicht verfügbar.")}
      </div>
    );
  if (!url) return <div className="h-40 animate-pulse rounded-xl bg-muted" />;
  return <img src={url} alt={alt} className="max-h-96 rounded-xl border border-border" />;
}

function ClickToLoad({ src, alt }: { src: string; alt: string }) {
  const t = useT();
  const [load, setLoad] = useState(false);
  let host = src;
  try {
    host = new URL(src).hostname;
  } catch {
    return null;
  }
  if (!load)
    return (
      <button
        type="button"
        onClick={() => setLoad(true)}
        className={cn(
          "inline-flex min-h-9 items-center gap-1 rounded-md border border-border bg-muted px-2 text-xs text-muted-foreground hover:text-foreground",
          FOCUS,
        )}
      >
        <ImageIcon className="size-3.5" aria-hidden />
        {t(`Load image from ${host}`, `Bild von ${host} laden`)}
      </button>
    );
  return (
    <img
      src={src}
      alt={alt}
      referrerPolicy="no-referrer"
      loading="lazy"
      className="max-h-96 rounded-xl border border-border"
    />
  );
}

export function ImageComponent({ props }: Props) {
  const fileId = text(props.file_id);
  const url = text(props.url);
  const alt = text(props.alt);
  const caption = optText(props.caption);
  const body = UUID.test(fileId) ? (
    <FileImage fileId={fileId} alt={alt} />
  ) : url.startsWith("https://") ? (
    <ClickToLoad src={url} alt={alt} />
  ) : null;
  if (!body) return null;
  return (
    <figure data-component="image" className="space-y-1">
      {body}
      {caption && (
        <figcaption className="text-xs text-muted-foreground">
          <Cited text={caption} />
        </figcaption>
      )}
    </figure>
  );
}

// ---------------------------------------------------------------------- tree

const NODE_TONE: Record<string, string> = {
  neutral: "border-border bg-card",
  ok: "border-transparent bg-[var(--tone-ok-bg)]",
  warn: "border-[var(--tone-warn-fg)]/40 bg-[var(--tone-warn-bg)]",
  error: "border-[var(--tone-error-fg)]/40 bg-[var(--tone-error-bg)]",
  info: "border-transparent bg-[var(--tone-info-bg)]",
  muted: "border-dashed border-border bg-muted/50 text-muted-foreground",
};

type TreeNodeData = Record<string, unknown>;

function children(node: TreeNodeData, depth: number): TreeNodeData[] {
  if (depth >= 4) return [];
  return objects(node.children)
    .filter((c) => typeof c.title === "string")
    .slice(0, 6);
}

function NodeBox({ node, className }: { node: TreeNodeData; className?: string }) {
  const tone = own(NODE_TONE, node.tone, "neutral");
  return (
    <div
      data-tone={tone}
      className={cn(
        "min-w-0 rounded-xl border px-3 py-2.5 text-center",
        NODE_TONE[tone],
        className,
      )}
    >
      <div className="font-semibold [overflow-wrap:anywhere]">
        <Cited text={text(node.title)} />
      </div>
      {optText(node.subtitle) && (
        <div className="text-xs text-muted-foreground">
          <Cited text={text(node.subtitle)} />
        </div>
      )}
      {optText(node.badge) && (
        <span className="mt-1 inline-block rounded-full bg-foreground/10 px-2 py-0.5 text-[0.75em] font-semibold">
          {inWords(text(node.badge))}
        </span>
      )}
    </div>
  );
}

function Branch({ node, depth }: { node: TreeNodeData; depth: number }) {
  const kids = children(node, depth);
  return (
    <div className="flex min-w-0 flex-1 flex-col">
      <NodeBox node={node} />
      {kids.length > 0 && (
        <>
          <FanConnector count={kids.length} />
          <div className="flex gap-2">
            {kids.map((k, i) => (
              <Branch key={i} node={k} depth={depth + 1} />
            ))}
          </div>
        </>
      )}
    </div>
  );
}

/** A phone's tree: the same nodes, indented, top to bottom. */
function Indented({ node, depth }: { node: TreeNodeData; depth: number }) {
  const kids = children(node, depth);
  return (
    <li>
      <NodeBox node={node} className="text-left" />
      {kids.length > 0 && (
        <ul className="ml-3 mt-1.5 space-y-1.5 border-l border-border pl-3">
          {kids.map((k, i) => (
            <Indented key={i} node={k} depth={depth + 1} />
          ))}
        </ul>
      )}
    </li>
  );
}

export function Tree({ props }: Props) {
  const title = optText(props.title);
  const root =
    typeof props.root === "object" && props.root !== null ? (props.root as TreeNodeData) : null;
  if (!root || typeof root.title !== "string") return null;
  const footnote = objects(props.footnote)
    .filter((n) => typeof n.title === "string")
    .slice(0, 4);
  const caption = optText(props.caption);
  return (
    <section data-component="tree" className="@container">
      <div className={cn(CARD, "p-3")}>
        {title && (
          <div className="mb-2 px-1 text-base font-semibold">
            <Cited text={title} />
          </div>
        )}
        <div data-layout="wide" className="hidden @lg:block">
          <Branch node={root} depth={0} />
        </div>
        <ul data-layout="narrow" className="space-y-1.5 @lg:hidden">
          <Indented node={root} depth={0} />
        </ul>
        {footnote.length > 0 && (
          <div className="mt-3 flex flex-col gap-2 border-t border-border pt-3 @lg:flex-row">
            {footnote.map((n, i) => (
              <NodeBox key={i} node={{ tone: "muted", ...n, children: [] }} className="flex-1" />
            ))}
          </div>
        )}
      </div>
      {caption && (
        <p className="mt-1.5 text-xs text-muted-foreground">
          <Cited text={caption} />
        </p>
      )}
    </section>
  );
}

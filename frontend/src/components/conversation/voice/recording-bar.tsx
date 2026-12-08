// The recording bar (spec 2026-12-08 goal 6), shown in place of the
// composer's row while the mic records or its words are transcribed:
// ✕ discards, the live waveform with the clock, ■ stops and puts the words in
// the box, ↑ stops and sends them. Esc cancels and Enter sends while it has
// focus. With reduced motion a static level meter replaces the scrolling
// waveform.
import {
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type KeyboardEvent,
  type RefObject,
} from "react";
import { ArrowUp, Square, X } from "lucide-react";

import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import type { Dictation } from "./use-dictation";
import { COUNTDOWN_FROM_MS, MAX_RECORDING_MS, formatClock, useElapsed } from "./recorder";
import {
  HISTORY_COLUMNS,
  LevelHistory,
  SAMPLE_MS,
  drawWaveform,
  openLevelMeter,
  smoothLevel,
  type WaveformColors,
} from "./waveform";

/** The reduced-motion meter changes gently, not 20 times a second. */
const STATIC_METER_MS = 200;
const COLORS_EVERY_MS = 1_000;
const REDUCED_MOTION = "(prefers-reduced-motion: reduce)";

// 44 px on touch screens, 36 px with a pointer (DESIGN.md, Buttons).
const BAR_BUTTON =
  "grid size-11 shrink-0 place-items-center rounded-full sm:size-9 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50";

function subscribeReducedMotion(onChange: () => void): () => void {
  if (typeof window.matchMedia !== "function") return () => undefined;
  const query = window.matchMedia(REDUCED_MOTION);
  query.addEventListener?.("change", onChange);
  return () => query.removeEventListener?.("change", onChange);
}

function prefersReducedMotion(): boolean {
  return typeof window.matchMedia === "function" && window.matchMedia(REDUCED_MOTION).matches;
}

function useReducedMotion(): boolean {
  return useSyncExternalStore(subscribeReducedMotion, prefersReducedMotion, () => false);
}

/** The theme's own colours, read again every second so a theme switch while
 *  recording follows: muted for silence, foreground for speech. */
function themeColors(element: Element): WaveformColors {
  const style = getComputedStyle(element);
  const speech = style.getPropertyValue("--foreground").trim() || style.color;
  const silence = style.getPropertyValue("--muted-foreground").trim() || speech;
  return { silence, speech };
}

/** Samples the microphone level while `stream` is live: into a scrolling
 *  canvas, or (reduced motion) into the returned level for a static meter.
 *  The waveform samples in its animation frame, one column per 50 ms that
 *  passed, so a hidden tab does no work. The AudioContext, the timer and the
 *  animation frame end with it. */
function useLevelSampling(
  stream: MediaStream | null,
  reduced: boolean,
  canvas: RefObject<HTMLCanvasElement | null>,
): number {
  const [staticLevel, setStaticLevel] = useState(0);
  useEffect(() => {
    if (!stream) return;
    const meter = openLevelMeter(stream);
    let level = 0;
    if (reduced) {
      const timer = setInterval(() => {
        level = smoothLevel(level, meter?.read() ?? 0);
        setStaticLevel(level);
      }, STATIC_METER_MS);
      return () => {
        clearInterval(timer);
        meter?.close();
      };
    }
    const history = new LevelHistory(HISTORY_COLUMNS);
    let sampledAt = performance.now();
    let colors: WaveformColors | null = null;
    let colorsAt = 0;
    let frame = 0;
    const draw = () => {
      frame = requestAnimationFrame(draw);
      const now = performance.now();
      if (now - sampledAt >= SAMPLE_MS) {
        // A late frame adds the columns it missed, so the row scrolls at one
        // speed; after a long pause (hidden tab) it starts again from now.
        const missed = Math.floor((now - sampledAt) / SAMPLE_MS);
        level = smoothLevel(level, meter?.read() ?? 0);
        for (let i = 0; i < Math.min(missed, HISTORY_COLUMNS); i += 1) history.push(level);
        sampledAt = missed > HISTORY_COLUMNS ? now : sampledAt + missed * SAMPLE_MS;
      }
      const element = canvas.current;
      if (!element) return;
      const width = element.clientWidth;
      const height = element.clientHeight;
      if (!width || !height) return;
      // Sharp on high-density screens: the bitmap is device pixels, the
      // drawing is in CSS pixels.
      const ratio = window.devicePixelRatio || 1;
      const pixelWidth = Math.round(width * ratio);
      const pixelHeight = Math.round(height * ratio);
      if (element.width !== pixelWidth) element.width = pixelWidth;
      if (element.height !== pixelHeight) element.height = pixelHeight;
      const context = element.getContext("2d");
      if (!context) return;
      context.setTransform(ratio, 0, 0, ratio, 0, 0);
      if (!colors || now - colorsAt > COLORS_EVERY_MS) {
        colors = themeColors(element);
        colorsAt = now;
      }
      const offset = Math.min(1, (now - sampledAt) / SAMPLE_MS);
      drawWaveform(context, history, { width, height, offset, colors });
    };
    const animate = typeof requestAnimationFrame === "function";
    if (animate) frame = requestAnimationFrame(draw);
    return () => {
      if (animate) cancelAnimationFrame(frame);
      meter?.close();
    };
  }, [stream, reduced, canvas]);
  return staticLevel;
}

export function RecordingBar({
  dictation,
  canSend,
  className,
}: {
  dictation: Dictation;
  /** The composer would send now (no answer running that blocks it). */
  canSend: boolean;
  className?: string;
}) {
  const t = useT();
  const reduced = useReducedMotion();
  const group = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const transcribing = dictation.phase === "transcribing";
  const level = useLevelSampling(transcribing ? null : dictation.stream, reduced, canvas);

  // Focus moves into the bar, so Esc and Enter reach it at once; and back
  // to it when transcribing disables the button that had it, so Esc still
  // cancels. Focus the person moved elsewhere stays there.
  useEffect(() => {
    group.current?.focus();
  }, []);
  useEffect(() => {
    const bar = group.current;
    if (!transcribing || !bar) return;
    const active = document.activeElement;
    if (!active || active === document.body || bar.contains(active)) bar.focus();
  }, [transcribing]);

  const elapsed = useElapsed(transcribing ? null : dictation.startedAt);
  const ending = !transcribing && elapsed >= COUNTDOWN_FROM_MS;
  const clock = ending
    ? t(
        `${formatClock(MAX_RECORDING_MS - elapsed)} left`,
        `noch ${formatClock(MAX_RECORDING_MS - elapsed)}`,
      )
    : formatClock(elapsed);

  function onKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    if (e.nativeEvent.isComposing) return;
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      dictation.discard();
      return;
    }
    // On a button, Enter is that button's own action.
    if (e.key === "Enter" && !e.shiftKey && e.target === e.currentTarget && !transcribing) {
      e.preventDefault();
      dictation.finish(canSend ? "send" : "insert");
    }
  }

  return (
    <div
      ref={group}
      role="group"
      aria-label={t("Recording", "Aufnahme")}
      tabIndex={-1}
      onKeyDown={onKeyDown}
      className={cn("flex min-w-0 items-center gap-1 focus-visible:outline-none", className)}
    >
      <button
        type="button"
        onClick={dictation.discard}
        aria-label={t("Cancel recording", "Aufnahme verwerfen")}
        title={t("Cancel recording", "Aufnahme verwerfen")}
        className={cn(BAR_BUTTON, "bg-muted text-foreground hover:bg-muted/70")}
      >
        <X className="size-4" aria-hidden />
      </button>
      <div className="flex h-11 min-w-0 flex-1 items-center gap-2 px-1 sm:h-9">
        {transcribing ? (
          // The bars collapse into one calm line until the text arrives.
          <div
            aria-hidden
            className="h-1 min-w-0 flex-1 animate-pulse rounded-full bg-muted-foreground/40 motion-reduce:animate-none"
          />
        ) : reduced ? (
          <div
            role="meter"
            aria-label={t("Microphone level", "Mikrofonpegel")}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round(level * 100)}
            className="h-1.5 min-w-0 flex-1 overflow-hidden rounded-full bg-muted"
          >
            <div
              className="h-full rounded-full bg-foreground"
              style={{ width: `${level * 100}%` }}
            />
          </div>
        ) : (
          <canvas ref={canvas} aria-hidden className="h-6 min-w-0 flex-1" />
        )}
        {transcribing ? (
          <span className="text-shimmer shrink-0 text-xs motion-reduce:animate-none">
            {t("Transcribing …", "Wird transkribiert …")}
          </span>
        ) : (
          <span
            aria-hidden
            className={cn(
              "shrink-0 font-mono text-xs tabular-nums",
              ending ? "text-status-error" : "text-muted-foreground",
            )}
          >
            {clock}
          </span>
        )}
      </div>
      <button
        type="button"
        onClick={() => dictation.finish("insert")}
        disabled={transcribing}
        aria-label={t("Stop and insert the text", "Stoppen und Text einfügen")}
        title={t("Stop and insert the text", "Stoppen und Text einfügen")}
        className={cn(BAR_BUTTON, "bg-muted text-foreground hover:bg-muted/70")}
      >
        <Square className="size-3.5 fill-current" aria-hidden />
      </button>
      <button
        type="button"
        onClick={() => dictation.finish("send")}
        disabled={transcribing || !canSend}
        aria-label={t("Stop and send", "Stoppen und senden")}
        title={t("Stop and send", "Stoppen und senden")}
        className={cn(BAR_BUTTON, "bg-primary text-primary-foreground")}
      >
        <ArrowUp className="size-4" aria-hidden />
      </button>
    </div>
  );
}

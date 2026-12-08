// The recording bar's live waveform (spec 2026-12-08 goal 6): the microphone
// level from a Web Audio AnalyserNode on the recorder's stream, a ring buffer
// of columns, and a canvas drawing where silence is a dot and speech a
// pill-shaped bar whose height follows the level. Columns scroll right to left.

/** How often a column is sampled. */
export const SAMPLE_MS = 50;
/** Below this (0..1) a column is silence: a dot, not a bar. */
export const SILENCE_LEVEL = 0.3;
/** From one column's centre to the next, in CSS pixels. */
export const COLUMN_STEP_PX = 6;
export const BAR_WIDTH_PX = 3;
export const DOT_SIZE_PX = 3;
/** The shortest bar, so quiet speech still reads as a bar, not a dot. */
export const MIN_BAR_PX = 6;
/** Enough columns for a 1500 px wide bar. */
export const HISTORY_COLUMNS = 256;

// The decibel range mapped onto 0..1: a laptop microphone's room noise sits
// near the floor, a normal speaking voice well above the silence level.
const FLOOR_DB = -60;
const CEILING_DB = -12;

/** A root-mean-square sample amplitude (0..1) as a level from 0 to 1. */
export function levelFromRms(rms: number): number {
  if (!(rms > 0)) return 0;
  const db = 20 * Math.log10(rms);
  return Math.min(1, Math.max(0, (db - FLOOR_DB) / (CEILING_DB - FLOOR_DB)));
}

/** The shown level moves toward the heard one: quickly up, slowly down, so
 *  bars do not flicker between syllables. */
export function smoothLevel(previous: number, next: number): number {
  const rate = next > previous ? 0.6 : 0.3;
  return previous + (next - previous) * rate;
}

/** The last `capacity` levels, newest first. */
export class LevelHistory {
  private readonly levels: number[];
  private head = 0;
  private count = 0;

  constructor(private readonly capacity: number) {
    this.levels = new Array<number>(capacity).fill(0);
  }

  get size(): number {
    return this.count;
  }

  push(level: number): void {
    this.head = (this.head + 1) % this.capacity;
    this.levels[this.head] = level;
    this.count = Math.min(this.count + 1, this.capacity);
  }

  /** 0 is the newest; undefined past the oldest kept. */
  at(index: number): number | undefined {
    if (index < 0 || index >= this.count) return undefined;
    return this.levels[(this.head - index + this.capacity) % this.capacity];
  }
}

/** A column's bar height in CSS pixels, or null for a dot (silence). */
export function columnHeight(level: number, height: number): number | null {
  if (level < SILENCE_LEVEL) return null;
  const speech = (level - SILENCE_LEVEL) / (1 - SILENCE_LEVEL);
  return MIN_BAR_PX + (Math.max(height, MIN_BAR_PX) - MIN_BAR_PX) * Math.min(1, speech);
}

export interface WaveformColors {
  silence: string;
  speech: string;
}

/** One frame, in CSS pixels (the caller scales the context for the device
 *  pixel ratio). `offset` (0..1) is how far the next sample is: every column
 *  has moved that share of a step to the left, so the row scrolls smoothly
 *  between samples. Columns not heard yet are dots. */
export function drawWaveform(
  ctx: CanvasRenderingContext2D,
  history: LevelHistory,
  {
    width,
    height,
    offset,
    colors,
  }: { width: number; height: number; offset: number; colors: WaveformColors },
): void {
  ctx.clearRect(0, 0, width, height);
  const middle = height / 2;
  const right = width - BAR_WIDTH_PX / 2;
  for (let index = 0; ; index += 1) {
    const x = right - (index + offset) * COLUMN_STEP_PX;
    if (x < -BAR_WIDTH_PX) break;
    const bar = columnHeight(history.at(index) ?? 0, height);
    ctx.beginPath();
    if (bar === null) {
      ctx.fillStyle = colors.silence;
      ctx.arc(x, middle, DOT_SIZE_PX / 2, 0, Math.PI * 2);
    } else {
      // A pill: two half circles joined by the bar's straight sides.
      const radius = BAR_WIDTH_PX / 2;
      const top = middle - bar / 2 + radius;
      const bottom = middle + bar / 2 - radius;
      ctx.fillStyle = colors.speech;
      ctx.arc(x, top, radius, Math.PI, 0);
      ctx.arc(x, bottom, radius, 0, Math.PI);
      ctx.closePath();
    }
    ctx.fill();
  }
}

export interface LevelMeter {
  /** The level right now, 0..1. */
  read(): number;
  /** Disconnects and closes the AudioContext; safe to call twice. */
  close(): void;
}

type AudioContextConstructor = new () => AudioContext;

/** A meter on the microphone stream, or null where the browser has no Web
 *  Audio (the bar then shows a row of dots). */
export function openLevelMeter(stream: MediaStream): LevelMeter | null {
  const scope = globalThis as unknown as {
    AudioContext?: AudioContextConstructor;
    webkitAudioContext?: AudioContextConstructor;
  };
  const Context = scope.AudioContext ?? scope.webkitAudioContext;
  if (!Context) return null;
  let context: AudioContext;
  try {
    context = new Context();
  } catch {
    return null;
  }
  let source: MediaStreamAudioSourceNode;
  let analyser: AnalyserNode;
  try {
    source = context.createMediaStreamSource(stream);
    analyser = context.createAnalyser();
    analyser.fftSize = 1024;
    source.connect(analyser);
  } catch {
    void context.close().catch(() => undefined);
    return null;
  }
  // Made after the mic tap, but a browser may still start it suspended.
  if (context.state === "suspended") void context.resume().catch(() => undefined);
  const samples = new Float32Array(analyser.fftSize);
  let closed = false;
  return {
    read() {
      if (closed) return 0;
      analyser.getFloatTimeDomainData(samples);
      let sum = 0;
      for (const sample of samples) sum += sample * sample;
      return levelFromRms(Math.sqrt(sum / samples.length));
    },
    close() {
      if (closed) return;
      closed = true;
      source.disconnect();
      analyser.disconnect();
      void context.close().catch(() => undefined);
    },
  };
}

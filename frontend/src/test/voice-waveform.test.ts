// The recording bar's waveform (spec 2026-12-08 goal 6): the microphone level
// from an AnalyserNode, a ring buffer of columns, and how a column is drawn
// (silence a dot, speech a rounded bar).
import { describe, expect, it, vi } from "vitest";

import {
  BAR_WIDTH_PX,
  COLUMN_STEP_PX,
  DOT_SIZE_PX,
  LevelHistory,
  MIN_BAR_PX,
  SILENCE_LEVEL,
  columnHeight,
  drawWaveform,
  levelFromRms,
  openLevelMeter,
  smoothLevel,
} from "@/components/conversation/voice/waveform";

describe("levelFromRms", () => {
  it("maps silence to 0, a loud voice to 1, and stays inside 0..1", () => {
    expect(levelFromRms(0)).toBe(0);
    expect(levelFromRms(0.0001)).toBe(0);
    expect(levelFromRms(1)).toBe(1);
    const quiet = levelFromRms(0.003);
    const speech = levelFromRms(0.05);
    expect(quiet).toBeLessThan(SILENCE_LEVEL);
    expect(speech).toBeGreaterThan(SILENCE_LEVEL);
    expect(speech).toBeLessThan(1);
  });
});

describe("smoothLevel", () => {
  it("rises faster than it falls, and moves toward the new level", () => {
    const up = smoothLevel(0, 1);
    const down = 1 - smoothLevel(1, 0);
    expect(up).toBeGreaterThan(0);
    expect(up).toBeLessThan(1);
    expect(up).toBeGreaterThan(down);
  });
});

describe("LevelHistory", () => {
  it("keeps the newest levels first and drops the oldest past its capacity", () => {
    const history = new LevelHistory(3);
    expect(history.size).toBe(0);
    expect(history.at(0)).toBeUndefined();
    for (const level of [0.1, 0.2, 0.3, 0.4]) history.push(level);
    expect(history.size).toBe(3);
    expect([history.at(0), history.at(1), history.at(2)]).toEqual([0.4, 0.3, 0.2]);
    expect(history.at(3)).toBeUndefined();
  });
});

describe("columnHeight", () => {
  it("is a dot below the silence threshold and a bar between the minimum and the full height", () => {
    expect(columnHeight(0, 24)).toBeNull();
    expect(columnHeight(SILENCE_LEVEL - 0.01, 24)).toBeNull();
    expect(columnHeight(SILENCE_LEVEL, 24)).toBe(MIN_BAR_PX);
    expect(columnHeight(1, 24)).toBe(24);
    const middle = columnHeight((SILENCE_LEVEL + 1) / 2, 24)!;
    expect(middle).toBeGreaterThan(MIN_BAR_PX);
    expect(middle).toBeLessThan(24);
  });
});

function fakeContext() {
  return {
    clearRect: vi.fn(),
    beginPath: vi.fn(),
    arc: vi.fn(),
    rect: vi.fn(),
    fill: vi.fn(),
    closePath: vi.fn(),
    setTransform: vi.fn(),
    fillStyle: "",
  };
}

describe("drawWaveform", () => {
  it("draws the newest column at the right edge, dots for silence and bars for speech", () => {
    const ctx = fakeContext();
    const fills: string[] = [];
    ctx.fill.mockImplementation(() => fills.push(ctx.fillStyle));
    const history = new LevelHistory(16);
    history.push(0); // older: silence
    history.push(1); // newest: loud
    const width = COLUMN_STEP_PX * 4;
    drawWaveform(ctx as unknown as CanvasRenderingContext2D, history, {
      width,
      height: 24,
      offset: 0,
      colors: { silence: "grey", speech: "black" },
    });
    expect(ctx.clearRect).toHaveBeenCalledWith(0, 0, width, 24);
    expect(ctx.arc).toHaveBeenCalled();
    expect(ctx.fill).toHaveBeenCalled();
    // The first shape drawn is the newest column, a speech bar at the right.
    expect(fills[0]).toBe("black");
    expect(fills.slice(1).every((colour) => colour === "grey")).toBe(true);
    // The rest of the row, older and not yet heard, is dots.
    expect(fills.length).toBeGreaterThanOrEqual(4);
    const firstX = ctx.arc.mock.calls[0][0] as number;
    expect(firstX).toBeGreaterThan(width - COLUMN_STEP_PX);
    expect(firstX).toBeLessThanOrEqual(width - BAR_WIDTH_PX / 2);
    // A dot is a circle of DOT_SIZE_PX across, in the vertical middle.
    const dot = ctx.arc.mock.calls.at(-1)!;
    expect(dot[1]).toBe(12);
    expect(dot[2]).toBe(DOT_SIZE_PX / 2);
  });

  it("shifts every column left as the next sample approaches", () => {
    const at = (offset: number) => {
      const ctx = fakeContext();
      const history = new LevelHistory(4);
      history.push(1);
      drawWaveform(ctx as unknown as CanvasRenderingContext2D, history, {
        width: 60,
        height: 24,
        offset,
        colors: { silence: "grey", speech: "black" },
      });
      expect(ctx.fill).toHaveBeenCalled();
      return ctx.arc.mock.calls[0][0] as number;
    };
    expect(at(0.5)).toBeCloseTo(at(0) - COLUMN_STEP_PX / 2);
  });
});

describe("openLevelMeter", () => {
  it("reads the analyser's RMS and closes the AudioContext once", () => {
    const close = vi.fn(async () => undefined);
    const source = { connect: vi.fn(), disconnect: vi.fn() };
    const analyser = {
      fftSize: 0,
      disconnect: vi.fn(),
      getFloatTimeDomainData: vi.fn((buffer: Float32Array) => buffer.fill(0.5)),
    };
    class Context {
      state = "running";
      close = close;
      resume = vi.fn(async () => undefined);
      createMediaStreamSource = vi.fn(() => source);
      createAnalyser = vi.fn(() => analyser);
    }
    vi.stubGlobal("AudioContext", Context);
    try {
      const meter = openLevelMeter({} as MediaStream)!;
      expect(source.connect).toHaveBeenCalledWith(analyser);
      expect(meter.read()).toBeCloseTo(levelFromRms(0.5));
      meter.close();
      meter.close();
      expect(close).toHaveBeenCalledTimes(1);
      expect(source.disconnect).toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("is null where the browser has no Web Audio", () => {
    vi.stubGlobal("AudioContext", undefined);
    try {
      expect(openLevelMeter({} as MediaStream)).toBeNull();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

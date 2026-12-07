import { toast } from "sonner";
import { afterEach, describe, expect, it, vi } from "vitest";

import { toastForEvent } from "@/lib/live/toast-for-event";
import type { RealtimeEvent } from "@/lib/live/types";

vi.mock("sonner", () => {
  const fn = Object.assign(vi.fn(), {
    success: vi.fn(),
    error: vi.fn(),
    warning: vi.fn(),
    info: vi.fn(),
  });
  return { toast: fn };
});

let seq = 0;
function runEnded(data: Record<string, unknown>): RealtimeEvent {
  seq += 1;
  return { id: `e${seq}`, type: "run.status", data: { run_id: "r", ...data } } as never;
}

afterEach(() => {
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("toastForEvent and finished runs (E2E D)", () => {
  it("stays quiet for a chat's run, whoever's it is", () => {
    toastForEvent(runEnded({ agent_id: "a1", state: "done", source: "chat" }));
    toastForEvent(runEnded({ agent_id: "a1", state: "failed", source: "chat" }));
    expect(toast.success).not.toHaveBeenCalled();
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("stays quiet for a rehearsal (test run): its result is on the Tests tab", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-03T10:00:00Z"));
    toastForEvent(runEnded({ agent_id: "a3", state: "done", source: "rehearsal" }));
    toastForEvent(runEnded({ agent_id: "a3", state: "failed", source: "rehearsal" }));
    toastForEvent(runEnded({ agent_id: "a3", state: "interrupted", source: "rehearsal" }));
    expect(toast.success).not.toHaveBeenCalled();
    expect(toast.error).not.toHaveBeenCalled();
    expect(toast.warning).not.toHaveBeenCalled();
  });

  it("toasts a background run in the reader's language", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-11-09T10:00:00Z"));
    const de = (en: string, german?: string) => german ?? en;
    toastForEvent(runEnded({ agent_id: "a2", state: "done", source: "cron" }), de);
    expect(toast.success).toHaveBeenCalledWith("Agent-Run abgeschlossen", {
      description: "Ein Hintergrund-Agent hat seinen Lauf beendet.",
    });
    vi.setSystemTime(new Date("2026-11-09T10:01:00Z"));
    toastForEvent(runEnded({ agent_id: "a2", state: "done", source: "cron" }));
    expect(toast.success).toHaveBeenLastCalledWith("Agent run finished", {
      description: "A background agent finished its run.",
    });
  });
});

describe("toastForEvent and decided approvals (E2E N7)", () => {
  const decided = (status: string): RealtimeEvent =>
    ({
      id: `d${(seq += 1)}`,
      type: "approval.decided",
      data: { approval_id: "ap", status },
    }) as never;

  it("calls an approval that expired expired, not rejected", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-11-23T10:00:00Z"));
    toastForEvent(decided("expired"));
    expect(toast).toHaveBeenLastCalledWith("Approval expired", {
      description: "Nobody decided it before the run ended.",
    });
    vi.setSystemTime(new Date("2026-11-23T10:01:00Z"));
    toastForEvent(decided("rejected"));
    expect(toast).toHaveBeenLastCalledWith("Approval rejected", {
      description: "A decision was made.",
    });
  });
});

describe("toastForEvent and finished batches", () => {
  it("toasts a batch.finished notification", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-06T10:00:00Z"));
    toastForEvent({
      id: "bf1",
      type: "notification.created",
      data: { kind: "batch.finished" },
    } as never);
    expect(toast).toHaveBeenLastCalledWith("Batch finished", expect.anything());
  });

  it("stays quiet for other notification kinds", () => {
    vi.mocked(toast).mockClear();
    toastForEvent({
      id: "bf2",
      type: "notification.created",
      data: { kind: "run.failed" },
    } as never);
    expect(toast).not.toHaveBeenCalled();
  });
});

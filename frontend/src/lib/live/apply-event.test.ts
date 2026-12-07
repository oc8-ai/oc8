import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";

import { applyEvent, liveQueryKeys } from "@/lib/live/apply-event";
import { notificationKeys } from "@/lib/notifications-api";
import type { RealtimeEvent } from "@/lib/live/types";

describe("notification.created", () => {
  it("invalidates the notification queries", () => {
    const qc = new QueryClient();
    qc.setQueryData(notificationKeys.unreadCount(), { count: 1 });
    qc.setQueryData(notificationKeys.list({}), { items: [] });
    applyEvent(qc, {
      id: "e1",
      type: "notification.created",
      data: { kind: "run.failed" },
    } as unknown as RealtimeEvent);
    expect(qc.getQueryState(notificationKeys.unreadCount())?.isInvalidated).toBe(true);
    expect(qc.getQueryState(notificationKeys.list({}))?.isInvalidated).toBe(true);
  });

  it("is resynced on reconnect", () => {
    expect(liveQueryKeys).toContainEqual(notificationKeys.all);
  });
});

describe("agent_test.suite", () => {
  const event = (data: Record<string, unknown>) =>
    ({ id: "e2", type: "agent_test.suite", data }) as unknown as RealtimeEvent;

  it("refreshes the tests tab, that suite and the versions list", () => {
    const qc = new QueryClient();
    qc.setQueryData(["agents", "a1", "tests"], {});
    qc.setQueryData(["agents", "a1", "test-suites", "s1"], {});
    qc.setQueryData(["agents", "a1", "versions"], {});
    qc.setQueryData(["agents", "a2", "tests"], {});
    applyEvent(qc, event({ agent_id: "a1", suite_id: "s1" }));
    expect(qc.getQueryState(["agents", "a1", "tests"])?.isInvalidated).toBe(true);
    expect(qc.getQueryState(["agents", "a1", "test-suites", "s1"])?.isInvalidated).toBe(true);
    expect(qc.getQueryState(["agents", "a1", "versions"])?.isInvalidated).toBe(true);
    expect(qc.getQueryState(["agents", "a2", "tests"])?.isInvalidated).toBe(false);
  });

  it("ignores an event without an agent id", () => {
    const qc = new QueryClient();
    qc.setQueryData(["agents", "a1", "tests"], {});
    applyEvent(qc, event({ suite_id: "s1" }));
    expect(qc.getQueryState(["agents", "a1", "tests"])?.isInvalidated).toBe(false);
  });
});

describe("agent_batch.changed", () => {
  it("refreshes the batch list and that batch, not another agent's", () => {
    const qc = new QueryClient();
    qc.setQueryData(["agents", "a1", "batches"], {});
    qc.setQueryData(["agents", "a1", "batches", "b1"], {});
    qc.setQueryData(["agents", "a1", "batches", "b1", "rows", { rehearsal: false }], {});
    qc.setQueryData(["agents", "a2", "batches"], {});
    applyEvent(qc, {
      id: "e3",
      type: "agent_batch.changed",
      data: { agent_id: "a1", batch_id: "b1", status: "running" },
    } as unknown as RealtimeEvent);
    expect(qc.getQueryState(["agents", "a1", "batches"])?.isInvalidated).toBe(true);
    expect(qc.getQueryState(["agents", "a1", "batches", "b1"])?.isInvalidated).toBe(true);
    expect(
      qc.getQueryState(["agents", "a1", "batches", "b1", "rows", { rehearsal: false }])
        ?.isInvalidated,
    ).toBe(true);
    expect(qc.getQueryState(["agents", "a2", "batches"])?.isInvalidated).toBe(false);
  });
});

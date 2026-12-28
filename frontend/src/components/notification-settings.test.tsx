import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { NotificationSettings } from "@/components/notification-settings";
import { api } from "@/lib/api";

const toastError = vi.fn();
vi.mock("sonner", () => ({ toast: { error: (msg: string) => toastError(msg) } }));

vi.mock("@/lib/api", () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn() },
  retryUnlessRefused: () => false,
}));

const settings = [
  { kind: "approval.created", pushEnabled: true, messengerEnabled: true },
  { kind: "clarification.created", pushEnabled: true, messengerEnabled: true },
  { kind: "board.available", pushEnabled: true, messengerEnabled: true },
  { kind: "run.failed", pushEnabled: true, messengerEnabled: true },
  { kind: "approval.decided", pushEnabled: true, messengerEnabled: true },
  { kind: "agent.message", pushEnabled: true, messengerEnabled: true },
  { kind: "batch.finished", pushEnabled: true, messengerEnabled: true },
  { kind: "flow.finished", pushEnabled: true, messengerEnabled: true },
  { kind: "agent_learned", pushEnabled: true, messengerEnabled: true },
  { kind: "agent_lesson_proposed", pushEnabled: true, messengerEnabled: true },
  { kind: "agent_rule_suggested", pushEnabled: true, messengerEnabled: true },
  { kind: "trigger.paused", pushEnabled: true, messengerEnabled: true },
  { kind: "data_rights.review", pushEnabled: true, messengerEnabled: true },
  { kind: "world.source_stopped", pushEnabled: true, messengerEnabled: true },
  { kind: "world.own_stopped", pushEnabled: true, messengerEnabled: true },
  { kind: "directory.changed_over", pushEnabled: true, messengerEnabled: true },
  { kind: "world.watch", pushEnabled: true, messengerEnabled: true },
  { kind: "messenger.link_ended", pushEnabled: true, messengerEnabled: true },
];

describe("NotificationSettings", () => {
  it("lists new approvals and questions, each with push and messenger", async () => {
    vi.mocked(api.get).mockResolvedValue(settings);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationSettings />
      </QueryClientProvider>,
    );
    expect(await screen.findByLabelText("New approvals: Push")).toBeTruthy();
    expect(screen.getByLabelText("New approvals: Messenger")).toBeTruthy();
    expect(screen.getByLabelText("Questions for you: Push")).toBeTruthy();
    expect(screen.getByLabelText("Questions for you: Messenger")).toBeTruthy();
  });

  it("lists the batch.finished kind", async () => {
    vi.mocked(api.get).mockResolvedValue(settings);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationSettings />
      </QueryClientProvider>,
    );
    expect(await screen.findByLabelText("Finished batches: Push")).toBeTruthy();
  });

  it("lists the directory.changed_over kind", async () => {
    vi.mocked(api.get).mockResolvedValue(settings);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationSettings />
      </QueryClientProvider>,
    );
    expect(await screen.findByLabelText("Changes of the list in “Who's who”: Push")).toBeTruthy();
  });

  it("lists a messenger link that ended", async () => {
    vi.mocked(api.get).mockResolvedValue(settings);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationSettings />
      </QueryClientProvider>,
    );
    expect(await screen.findByLabelText("Your messenger is no longer linked: Push")).toBeTruthy();
  });

  it("lists news at the person's watches", async () => {
    vi.mocked(api.get).mockResolvedValue(settings);
    render(
      <QueryClientProvider client={new QueryClient()}>
        <NotificationSettings />
      </QueryClientProvider>,
    );
    expect(await screen.findByLabelText("News at your watches: Push")).toBeTruthy();
    // Also for who no longer has the overview in the menu.
    const link = screen.getByRole("link", { name: "To my watches and what I have shared" });
    expect(link.getAttribute("href")).toBe("/overview");
  });

  it("lists the trigger.paused kind", async () => {
    vi.mocked(api.get).mockResolvedValue(settings);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationSettings />
      </QueryClientProvider>,
    );
    expect(await screen.findByLabelText("Paused flow triggers: Push")).toBeTruthy();
    expect(screen.getByLabelText("Paused flow triggers: Messenger")).toBeTruthy();
  });

  it("lists the data_rights.review kind", async () => {
    vi.mocked(api.get).mockResolvedValue(settings);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationSettings />
      </QueryClientProvider>,
    );
    expect(await screen.findByLabelText("Data access of agents: Push")).toBeTruthy();
    expect(screen.getByLabelText("Data access of agents: Messenger")).toBeTruthy();
  });

  it("lists the kinds of a source that stopped", async () => {
    vi.mocked(api.get).mockResolvedValue(settings);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationSettings />
      </QueryClientProvider>,
    );
    expect(await screen.findByLabelText("Systems that are no longer read: Push")).toBeTruthy();
    expect(screen.getByLabelText("Your own accounts that are no longer read: Push")).toBeTruthy();
  });

  it("lists the flow.finished kind", async () => {
    vi.mocked(api.get).mockResolvedValue(settings);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationSettings />
      </QueryClientProvider>,
    );
    expect(await screen.findByLabelText("Finished flows: Push")).toBeTruthy();
  });

  it("lists the rule suggestion notification", async () => {
    vi.mocked(api.get).mockResolvedValue(settings);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationSettings />
      </QueryClientProvider>,
    );
    expect(await screen.findByLabelText("A rule suggestion from approvals: Push")).toBeTruthy();
    expect(screen.getByLabelText("A rule suggestion from approvals: Messenger")).toBeTruthy();
  });

  it("sends a PUT with the changed value", async () => {
    vi.mocked(api.get).mockResolvedValue(settings);
    vi.mocked(api.put).mockResolvedValue(settings);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationSettings />
      </QueryClientProvider>,
    );
    const sw = await screen.findByLabelText("Failed agents: Push");
    await waitFor(() => expect((sw as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(sw);
    await waitFor(() => expect(api.put).toHaveBeenCalled());
    expect(api.put).toHaveBeenCalledWith(
      "/notifications/settings",
      settings.map((s) => (s.kind === "run.failed" ? { ...s, pushEnabled: false } : s)),
    );
  });

  it("says so when the save fails", async () => {
    vi.mocked(api.get).mockResolvedValue(settings);
    vi.mocked(api.put).mockRejectedValue(new Error("network down"));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationSettings />
      </QueryClientProvider>,
    );
    const sw = await screen.findByLabelText("Failed agents: Push");
    await waitFor(() => expect((sw as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(sw);
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Could not save your notification settings"),
    );
  });
});

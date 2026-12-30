import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({
  setState: vi.fn(),
  endFollowup: vi.fn(),
  deleteNote: vi.fn(),
  updateNote: vi.fn(),
  createNote: vi.fn(),
  restoreNote: vi.fn(),
  acceptNote: vi.fn(),
  rejectNote: vi.fn(),
  pause: vi.fn(),
  resume: vi.fn(),
  cancelRun: vi.fn(),
  agentId: "agent-1" as string | undefined,
  cron: "0 9 * * *",
  followupEnabled: true,
  stopVia: "cancel" as string | null,
  lastSkipReason: null as string | null,
  blocked: false,
}));

vi.mock("@/lib/hooks-copilot", () => ({
  copilotKeys: { delegations: ["copilot", "delegations"] },
  useCopilotProfile: () => ({
    data: {
      displayName: "Copilot",
      avatar: { shape: "round", color: "indigo" },
      pausedAt: null,
      status: "ready",
      activeCount: 0,
      agentId: m.agentId,
    },
  }),
  usePauseCopilot: () => ({ mutate: m.pause, isPending: false }),
  useResumeCopilot: () => ({ mutate: m.resume, isPending: false }),
  useResponsibilities: () => ({
    data: [
      {
        id: "r1",
        title: m.blocked ? "" : "Watch the invoice",
        goal: m.blocked ? "" : "Tell me when it is paid",
        state: "active",
        nextStep: m.blocked ? "" : "Check the bank feed",
        hiddenBecause: m.blocked ? "blocked" : null,
        notifyRule: "risks_and_decisions",
        originChannel: null,
        lastUpdateAt: null,
        createdAt: "2026-10-01T00:00:00Z",
        chatSessionId: "s1",
      },
    ],
  }),
  useSetResponsibilityState: () => ({ mutate: m.setState, isPending: false }),
  useFollowups: () => ({
    data: [
      {
        id: "f1",
        responsibilityId: "r1",
        responsibilityTitle: m.blocked ? "" : "Watch the invoice",
        hiddenBecause: m.blocked ? "blocked" : null,
        kind: "cron",
        cronExpression: m.cron,
        timezone: "Europe/Berlin",
        nextRunAt: "2026-10-05T07:00:00Z",
        endsAt: "2026-11-01T00:00:00Z",
        enabled: m.followupEnabled,
        lastSkipReason: m.lastSkipReason,
      },
    ],
  }),
  useEndFollowup: () => ({ mutate: m.endFollowup, isPending: false }),
  useCopilotDelegations: () => ({
    data: [
      {
        id: "run-1",
        agentId: "x",
        state: "running",
        steps: 1,
        toolCalls: [],
        stopVia: m.stopVia,
      },
    ],
  }),
  useCopilotNotes: () => ({
    data: [
      { id: "n1", content: "Prefers short answers", createdAt: "2026-10-01T00:00:00Z" },
      {
        id: "n2",
        content: "Confirm the meeting room before booking.",
        createdAt: "2026-10-02T00:00:00Z",
        origin: "learned",
        status: "approved",
        archived: false,
      },
      {
        id: "n3",
        content: "Ask before sending mail on my behalf.",
        createdAt: "2026-10-03T00:00:00Z",
        origin: "learned",
        status: "pending",
        archived: false,
      },
      {
        id: "n4",
        content: "Uses the old calendar.",
        createdAt: "2026-09-01T00:00:00Z",
        origin: "agent",
        status: "approved",
        archived: true,
      },
      {
        id: "n5",
        content: "Leads the Berlin office",
        createdAt: "2026-10-01T00:00:00Z",
        origin: "manual",
        kind: "always",
        title: "Role",
        // Where the organisation is; elsewhere the end is on another day.
        expiresAt: "2999-07-01T12:00:00Z",
        lastDay: "2999-07-01",
        writtenByMe: true,
      },
      {
        id: "n6",
        content: "On holiday",
        createdAt: "2026-10-01T00:00:00Z",
        kind: "lookup",
        title: "On holiday",
        expiresAt: "2020-07-02T10:00:00Z",
        lastDay: "2020-07-01",
      },
      {
        id: "n7",
        content: "Heron budget",
        createdAt: "2026-10-01T00:00:00Z",
        kind: "always",
        title: "Heron budget",
        onlyWhenNeeded: true,
      },
      {
        id: "n8",
        content: "Osprey budget",
        createdAt: "2026-10-01T00:00:00Z",
        kind: "always",
        title: "Osprey budget",
        localModelOnly: true,
      },
    ],
    isLoading: false,
  }),
  useDeleteCopilotNote: () => ({ mutate: m.deleteNote, isPending: false }),
  useCreateCopilotNote: () => ({ mutateAsync: m.createNote, isPending: false }),
  useUpdateCopilotNote: () => ({ mutateAsync: m.updateNote, isPending: false }),
  useCopilotNoteAction: (action: "restore" | "accept" | "reject") => ({
    mutate: { restore: m.restoreNote, accept: m.acceptNote, reject: m.rejectNote }[action],
    isPending: false,
  }),
}));

vi.mock("@/lib/hooks", () => ({
  useCancelRun: (_runId: string, via?: string | null) => ({
    mutate: (...args: unknown[]) => m.cancelRun(...args, via),
    isPending: false,
  }),
}));

vi.mock("@/components/run-step-timeline", () => ({
  RunStepTimeline: ({ variant }: { variant?: string }) => (
    <div data-testid="timeline" data-variant={variant ?? "list"} />
  ),
}));

vi.mock("@/components/dashboard/widgets/needs-me-widget", () => ({
  // The dashboard tile (wrapper) adds a title; the bare body does not.
  NeedsMeWidget: ({ agentId }: { agentId?: string }) => (
    <div data-testid="needs-me">
      <span>Waiting on me</span>
      {agentId}
    </div>
  ),
  NeedsMeWidgetBody: ({ agentId }: { agentId?: string }) => (
    <div data-testid="needs-me">{agentId}</div>
  ),
}));

import { CopilotPersonaHeader } from "@/components/copilot-persona";
import { CopilotWorkPanel } from "@/components/copilot-work-panel";
import { ApiError } from "@/lib/api";
import { isWorkPanelTab } from "@/components/copilot-work-rail";

function wrap(ui: React.ReactNode) {
  return render(<QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>);
}

function openTab(name: RegExp) {
  fireEvent.mouseDown(screen.getByRole("tab", { name }), { button: 0 });
}

beforeEach(() => {
  vi.clearAllMocks();
  m.agentId = "agent-1";
  m.cron = "0 9 * * *";
  m.followupEnabled = true;
  m.stopVia = "cancel";
  m.lastSkipReason = null;
  m.blocked = false;
});

describe("CopilotWorkPanel", () => {
  it("activity tab shows the responsibility and pauses / completes it", () => {
    wrap(<CopilotWorkPanel />);
    expect(screen.getByText("Watch the invoice")).toBeInTheDocument();
    expect(screen.getByText("Tell me when it is paid")).toBeInTheDocument();
    expect(screen.getByText(/Check the bank feed/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    expect(m.setState).toHaveBeenCalledWith({ id: "r1", state: "paused" });
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(m.setState).toHaveBeenCalledWith({ id: "r1", state: "done" });
  });

  it("scheduled tab shows zone and end, and ends the schedule", () => {
    wrap(<CopilotWorkPanel />);
    openTab(/scheduled/i);
    expect(screen.getByText(/Europe\/Berlin/)).toBeInTheDocument();
    expect(screen.getByText(/Ends:/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "End schedule" }));
    expect(m.endFollowup).toHaveBeenCalledWith("f1");
  });

  it("says a follow-up was skipped because the organisation is not active", () => {
    m.followupEnabled = false;
    m.lastSkipReason = "tenant_inactive";
    wrap(<CopilotWorkPanel />);
    openTab(/scheduled/i);
    expect(screen.getByText("Skipped: the organisation is not active")).toBeInTheDocument();
  });

  it("says that a follow-up waits for a local model, also while it is on", () => {
    m.lastSkipReason = "local_model_needed";
    wrap(<CopilotWorkPanel />);
    openTab(/scheduled/i);
    expect(screen.getByText(/follow-up.*needs a local model.*planned anew/)).toBeInTheDocument();
  });

  it("says that a responsibility comes from a blocked system, and it can still be ended", () => {
    m.blocked = true;
    wrap(<CopilotWorkPanel />);
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(/blocked/);
    expect(screen.queryByRole("button", { name: /Oscar/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(m.setState).toHaveBeenCalledWith({ id: "r1", state: "done" });
    openTab(/scheduled/i);
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(/blocked/);
    fireEvent.click(screen.getByRole("button", { name: "End schedule" }));
    expect(m.endFollowup).toHaveBeenCalledWith("f1");
  });

  it.each([true, false])("says that a follow-up met a blocked system (still on: %s)", (on) => {
    m.followupEnabled = on;
    m.lastSkipReason = "system_blocked";
    wrap(<CopilotWorkPanel />);
    openTab(/scheduled/i);
    expect(screen.getByText(/^Skipped:.*administrators have blocked/)).toBeInTheDocument();
  });

  it("names the weekday of a weekly schedule, and falls back to the raw cron", () => {
    m.cron = "30 8 * * 1";
    const { unmount } = wrap(<CopilotWorkPanel />);
    openTab(/scheduled/i);
    expect(screen.getByText("Weekly on Monday at 08:30")).toBeInTheDocument();
    unmount();
    m.cron = "30 8 * * 1,3";
    wrap(<CopilotWorkPanel />);
    openTab(/scheduled/i);
    expect(screen.getByText("30 8 * * 1,3")).toBeInTheDocument();
  });

  it("the three stop controls call three different things", () => {
    wrap(
      <>
        <CopilotPersonaHeader variant="page" />
        <CopilotWorkPanel />
      </>,
    );
    // Page pause (header) -- the panel's own "Pause" is per-responsibility.
    fireEvent.click(screen.getAllByRole("button", { name: "Pause" })[0]);
    expect(m.pause).toHaveBeenCalledTimes(1);
    expect(m.cancelRun).not.toHaveBeenCalled();
    expect(m.endFollowup).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(m.cancelRun).toHaveBeenCalledTimes(1);
    expect(m.pause).toHaveBeenCalledTimes(1);
    expect(m.endFollowup).not.toHaveBeenCalled();

    openTab(/scheduled/i);
    fireEvent.click(screen.getByRole("button", { name: "End schedule" }));
    expect(m.endFollowup).toHaveBeenCalledTimes(1);
    expect(m.pause).toHaveBeenCalledTimes(1);
    expect(m.cancelRun).toHaveBeenCalledTimes(1);
    expect(m.setState).not.toHaveBeenCalled();
  });

  it("shows a delegated run as plain-word step cards, numbers behind Details", () => {
    wrap(<CopilotWorkPanel />);
    // The cards variant: one card per step, token counts in its Details row
    // (run-step-timeline.test.tsx covers what the variant renders).
    expect(screen.getByTestId("timeline")).toHaveAttribute("data-variant", "cards");
    expect(screen.queryByText(/Eingabe|budget/i)).toBeNull();
  });

  it("waiting tab scopes the queue to the Copilot agent", () => {
    wrap(<CopilotWorkPanel />);
    openTab(/waiting/i);
    expect(screen.getByTestId("needs-me")).toHaveTextContent("agent-1");
    // Only the dashboard tile carries the "Waiting on me" title.
    expect(screen.queryByText("Waiting on me")).toBeNull();
  });

  it("opens on the tab a link asks for (a lesson's notification: Notes)", () => {
    wrap(<CopilotWorkPanel initialTab="notes" />);
    expect(screen.getByRole("tab", { name: /notes/i })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText(/Only you can see them/)).toBeInTheDocument();
    expect(isWorkPanelTab("notes")).toBe(true);
    expect(isWorkPanelTab("memory")).toBe(false);
    expect(isWorkPanelTab(["notes"])).toBe(false);
  });

  it("notes tab deletes a note", () => {
    wrap(<CopilotWorkPanel />);
    openTab(/notes/i);
    expect(screen.getByText(/Only you can see them/)).toBeInTheDocument();
    const first = screen.getByText("Prefers short answers").closest("li") as HTMLElement;
    fireEvent.click(within(first).getByRole("button", { name: "Delete" }));
    expect(m.deleteNote).toHaveBeenCalledWith("n1", expect.anything());
  });

  it("notes tab marks learned notes and lets the member decide a proposal", () => {
    // The note's buttons wait while its action runs; this one is done at once.
    m.acceptNote.mockImplementation((_id: string, o: { onSettled: () => void }) => o.onSettled());
    wrap(<CopilotWorkPanel />);
    openTab(/notes/i);
    const learned = screen
      .getByText("Confirm the meeting room before booking.")
      .closest("li") as HTMLElement;
    expect(within(learned).getByText("Learned")).toBeInTheDocument();
    const proposals = screen.getByRole("region", { name: "Proposals" });
    expect(
      within(proposals).getByText("Ask before sending mail on my behalf."),
    ).toBeInTheDocument();
    fireEvent.click(within(proposals).getByRole("button", { name: "Accept" }));
    expect(m.acceptNote).toHaveBeenCalledWith("n3", expect.anything());
    fireEvent.click(within(proposals).getByRole("button", { name: "Discard" }));
    expect(m.rejectNote).toHaveBeenCalledWith("n3", expect.anything());
  });

  it("notes tab rewords a note and restores an archived one", () => {
    m.updateNote.mockResolvedValue(undefined);
    wrap(<CopilotWorkPanel />);
    openTab(/notes/i);
    expect(screen.queryByText("Uses the old calendar.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Archived/ }));
    fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    expect(m.restoreNote).toHaveBeenCalledWith("n4", expect.anything());

    const first = screen.getByText("Prefers short answers").closest("li") as HTMLElement;
    fireEvent.click(within(first).getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Note"), {
      target: { value: "Prefers bullet points" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(m.updateNote).toHaveBeenCalledWith({ id: "n1", content: "Prefers bullet points" });
  });

  it("notes tab says what is always present and what has expired", () => {
    wrap(<CopilotWorkPanel initialTab="notes" />);
    const always = screen.getByText("Leads the Berlin office").closest("li") as HTMLElement;
    expect(within(always).getByText("Role")).toBeInTheDocument();
    expect(within(always).getByText("Always present")).toBeInTheDocument();
    const day = new Date(2999, 6, 1).toLocaleDateString();
    expect(within(always).getByText(`Until ${day}`)).toBeInTheDocument();
    expect(within(always).queryByText(/Expired/)).toBeNull();
    const ended = screen.getByText("On holiday").closest("li") as HTMLElement;
    expect(within(ended).getByText(/Expired/)).toBeInTheDocument();
    expect(within(ended).queryByText("Always present")).toBeNull();
  });

  it("notes tab says which note Oscar reads only when it is needed", () => {
    wrap(<CopilotWorkPanel initialTab="notes" />);
    const kept = screen.getByText("Heron budget").closest("li") as HTMLElement;
    expect(within(kept).getByText(/only when it is needed/)).toBeInTheDocument();
    expect(within(kept).queryByText("Always present")).toBeNull();
    expect(screen.getAllByText(/only when it is needed/)).toHaveLength(1);
  });

  it("notes tab says which note only a local model is given", () => {
    wrap(<CopilotWorkPanel initialTab="notes" />);
    const kept = screen.getByText("Osprey budget").closest("li") as HTMLElement;
    expect(within(kept).getByText(/Only used with a local model/)).toBeInTheDocument();
    expect(within(kept).queryByText("Always present")).toBeNull();
    expect(screen.getAllByText(/Only used with a local model/)).toHaveLength(1);
  });

  it("notes tab prolongs an expired note and sends nothing else", async () => {
    m.updateNote.mockReset().mockResolvedValue(undefined);
    wrap(<CopilotWorkPanel initialTab="notes" />);
    const ended = screen.getByText("On holiday").closest("li") as HTMLElement;
    fireEvent.click(within(ended).getByRole("button", { name: "Edit" }));
    const day = screen.getByLabelText("Valid until") as HTMLInputElement;
    // The last day on which it held.
    expect(day.value).toBe("2020-07-01");
    fireEvent.change(day, { target: { value: "2999-03-31" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(m.updateNote).toHaveBeenCalledWith({
      id: "n6",
      lastDay: "2999-03-31",
    });
    await waitFor(() => expect(screen.queryByLabelText("Valid until")).toBeNull());
  });

  it("notes tab takes the title and the end off a note", () => {
    m.updateNote.mockReset().mockResolvedValue(undefined);
    wrap(<CopilotWorkPanel initialTab="notes" />);
    const always = screen.getByText("Leads the Berlin office").closest("li") as HTMLElement;
    fireEvent.click(within(always).getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: " " } });
    fireEvent.change(screen.getByLabelText("Valid until"), { target: { value: "" } });
    fireEvent.click(screen.getByLabelText("Always present"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(m.updateNote).toHaveBeenCalledWith({
      id: "n5",
      title: null,
      kind: "lookup",
      lastDay: null,
    });
  });

  it("notes tab writes a note, and asks first when there is a similar one", async () => {
    const similar = new ApiError("similar", 409, {
      detail: {
        code: "similar_notes",
        notes: [{ id: "n1", title: "Prefers short answers", content: "Prefers short answers" }],
      },
    });
    m.createNote.mockReset().mockRejectedValueOnce(similar).mockResolvedValue(undefined);
    wrap(<CopilotWorkPanel initialTab="notes" />);
    fireEvent.click(screen.getByRole("button", { name: "Write a note" }));
    fireEvent.change(screen.getByLabelText("Note"), { target: { value: "Prefers long answers" } });
    fireEvent.click(screen.getByLabelText("Always present"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    const written = { content: "Prefers long answers", kind: "always" };
    expect(m.createNote).toHaveBeenLastCalledWith(written);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Prefers short answers");
    fireEvent.click(within(alert).getByRole("button", { name: "Replace" }));
    // All that the form shows: the old note may have a title and an end.
    expect(m.createNote).toHaveBeenLastCalledWith({
      ...written,
      title: null,
      lastDay: null,
      replaces: ["n1"],
    });
    await waitFor(() => expect(screen.queryByLabelText("Note")).toBeNull());
  });

  it("notes tab keeps both when told so", async () => {
    const similar = new ApiError("similar", 409, {
      detail: { code: "similar_notes", notes: [{ id: "n1", title: "A", content: "A" }] },
    });
    m.createNote.mockReset().mockRejectedValueOnce(similar).mockResolvedValue(undefined);
    wrap(<CopilotWorkPanel initialTab="notes" />);
    fireEvent.click(screen.getByRole("button", { name: "Write a note" }));
    fireEvent.change(screen.getByLabelText("Note"), { target: { value: "B" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    fireEvent.click(await screen.findByRole("button", { name: "Keep both" }));
    expect(m.createNote).toHaveBeenLastCalledWith({ content: "B", keepBoth: true });
  });

  it("notes tab names the limit of the notes that are always present", async () => {
    m.createNote
      .mockReset()
      .mockRejectedValue(new ApiError("full", 409, { detail: { code: "always_full", notes: [] } }));
    wrap(<CopilotWorkPanel initialTab="notes" />);
    fireEvent.click(screen.getByRole("button", { name: "Write a note" }));
    fireEvent.change(screen.getByLabelText("Note"), { target: { value: "B" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("20 notes and 2,000 characters");
    // What was written is still there.
    expect(screen.getByLabelText("Note")).toHaveValue("B");
  });

  it.each([
    ["note_busy", 409, /Oscar is changing this note/],
    ["note_changed", 409, /changed in the meantime/],
    ["note_blocked", 409, /administrators have blocked.* only delete it/],
    [
      "newer_note_blocked",
      409,
      /newer version of this note.*bring this one back when the block ends/,
    ],
    ["credential", 422, /can't hold a password/],
    ["past_end", 422, /in the past/],
    ["far_end", 422, /too far away/],
    ["lesson_too_long", 422, /Shorten it/],
    ["something new", 422, /Couldn't save the change/],
  ])("notes tab says %s in its own words", async (code, status, words) => {
    const raw = "text of the server";
    const refused = new ApiError(raw, status, { detail: { code, message: raw, notes: [] } });
    m.createNote.mockReset().mockRejectedValue(refused);
    wrap(<CopilotWorkPanel initialTab="notes" />);
    fireEvent.click(screen.getByRole("button", { name: "Write a note" }));
    fireEvent.change(screen.getByLabelText("Note"), { target: { value: "B" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(words);
    expect(alert).not.toHaveTextContent(raw);
  });

  it("notes tab says why a note could not be restored", () => {
    m.restoreNote.mockImplementationOnce(
      (_id: string, o: { onSettled: () => void; onError: (e: Error) => void }) => {
        o.onError(new ApiError("full", 409, { detail: { code: "always_full", notes: [] } }));
        o.onSettled();
      },
    );
    wrap(<CopilotWorkPanel initialTab="notes" />);
    fireEvent.click(screen.getByRole("button", { name: /Archived/ }));
    fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    expect(screen.getByRole("alert")).toHaveTextContent("20 notes and 2,000 characters");
  });

  it("waiting tab never renders the unscoped queue before the profile is known", () => {
    m.agentId = undefined;
    wrap(<CopilotWorkPanel />);
    openTab(/waiting/i);
    expect(screen.queryByTestId("needs-me")).toBeNull();
  });

  it("cancelling a responsibility asks first, then calls the mutation once", async () => {
    wrap(<CopilotWorkPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(m.setState).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "Cancel responsibility" }));
    expect(m.setState).toHaveBeenCalledTimes(1);
    expect(m.setState).toHaveBeenCalledWith({ id: "r1", state: "cancelled" });
  });

  it("stops a delegated run through the door the server names", () => {
    m.stopVia = "stop";
    wrap(<CopilotWorkPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(m.cancelRun).toHaveBeenCalledWith(undefined, expect.anything(), "stop");
  });

  it("offers no Stop for a delegated run the member may not stop", () => {
    m.stopVia = null;
    wrap(<CopilotWorkPanel />);
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
  });

  it("a successful run Stop refreshes the delegations list", () => {
    const qc = new QueryClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    m.cancelRun.mockImplementation((_v: unknown, o: { onSuccess: () => void }) => o.onSuccess());
    render(
      <QueryClientProvider client={qc}>
        <CopilotWorkPanel />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(spy).toHaveBeenCalledWith({ queryKey: ["copilot", "delegations"] });
  });
});

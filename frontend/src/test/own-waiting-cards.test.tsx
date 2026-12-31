// A member's own cards on the web: found in every list that says what waits,
// decided through the chat's own door, and following a decision made elsewhere.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), may: true }));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  api: { get: m.get, post: m.post },
}));
vi.mock("@/lib/governance-hooks", async (orig) => ({
  ...(await orig<typeof import("@/lib/governance-hooks")>()),
  useMay: () => () => m.may,
}));

import { TurnApprovalCards } from "@/components/conversation/turn-approval-cards";
import { ApprovalsWidgetBody } from "@/components/dashboard/widgets/approvals-widget";
import { NeedsMeWidgetBody } from "@/components/dashboard/widgets/needs-me-widget";
import { ApiError } from "@/lib/api";
import { useCopilotWorkCount } from "@/lib/copilot-work-count";
import * as hooks from "@/lib/hooks";
import type { Approval } from "@/lib/hooks";
import * as copilotHooks from "@/lib/hooks-copilot";
import { applyEvent } from "@/lib/live/apply-event";

const own: Approval = {
  id: "own-1",
  agentId: "oscar",
  title: "Oscar on behalf of Lona: change Odoo (update_record)",
  detail: "",
  amount: null,
  time: "",
  status: "pending",
  actionType: "tool_send",
  runId: "r1",
  toolName: "update_record",
  toolArguments: { note: "Paid" },
  createdAt: "2026-12-31T08:00:00Z",
  directAccess: {
    sessionId: "s1",
    toolKey: "odoo",
    label: "Odoo",
    memberName: "Lona",
    account: "own",
    decider: "member",
    grantId: null,
    grantActive: false,
  },
};
/** What the server says of an own card while its system is blocked. */
const blocked: Approval = {
  ...own,
  title: "",
  toolName: null,
  toolArguments: {},
  contentHidden: true,
  partWithheld: true,
  hiddenBecause: "blocked",
  directAccess: {
    ...own.directAccess!,
    sessionId: "",
    toolKey: "",
    label: "",
    memberName: "",
    account: null,
  },
};

const LIST = "/chat/direct-access/approvals";
let cards: Approval[];
/** What the server holds by now, also of cards that left the list. */
let row: Approval;
let qc: QueryClient;
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={qc}>{children}</QueryClientProvider>
);
const ignore = () => {};

beforeEach(() => {
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  cards = [own];
  row = own;
  m.may = true;
  m.get.mockReset();
  m.post.mockReset();
  m.get.mockImplementation((url: string) => {
    if (url === LIST || url.startsWith(`${LIST}?`)) return Promise.resolve(cards);
    if (url === `${LIST}/${row.id}`) return Promise.resolve(row);
    if (url.endsWith("/direct-access")) return Promise.resolve([]);
    return Promise.reject(new ApiError(`no ${url}`, 404));
  });
  m.post.mockResolvedValue({ ...own, status: "rejected" });
  vi.spyOn(hooks, "useApprovals").mockReturnValue({ data: undefined, isPending: false } as never);
  vi.spyOn(hooks, "useClarifications").mockReturnValue({ data: [], isPending: false } as never);
  vi.spyOn(hooks, "useRuns").mockReturnValue({ data: [], isPending: false } as never);
  vi.spyOn(hooks, "useRun").mockReturnValue({ data: undefined, isError: true } as never);
  vi.spyOn(hooks, "useStanding").mockReturnValue({
    pending: false,
    seats: [],
    unrestricted: false,
    decidesEverywhere: false,
    unassigned: true,
    displayName: "Lona",
    role: "member",
  });
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const page = () =>
  render(<ApprovalsWidgetBody inline config={{}} onConfigChange={ignore} />, { wrapper });
const panel = () =>
  render(<NeedsMeWidgetBody agentId="oscar" config={{}} onConfigChange={ignore} />, { wrapper });

describe("the Approvals page", () => {
  it("shows an own card to a member without a department, and no word about one", async () => {
    page();
    fireEvent.click(await screen.findByRole("button", { name: /change Odoo/ }));
    expect(screen.getByText("Paid")).toBeInTheDocument();
    expect(screen.queryByText(/not assigned to a department/i)).toBeNull();
    expect(screen.getByRole("link", { name: "Open the chat" })).toHaveAttribute(
      "href",
      "/oscar?session=s1",
    );
  });

  it("decides it through the chat's door, never through the department's", async () => {
    page();
    fireEvent.click(await screen.findByRole("button", { name: /change Odoo/ }));
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(m.post).toHaveBeenCalledTimes(1));
    expect(m.post.mock.calls[0][0]).toBe(`${LIST}/own-1/decision`);
    expect(await screen.findByText("Decided by you")).toBeInTheDocument();
  });

  it("says that a department is missing where nothing of their own waits", async () => {
    // Backs a live access: in the list, but nothing to decide.
    cards = [{ ...own, status: "approved" }];
    page();
    expect(await screen.findByText(/not assigned to a department/i)).toBeInTheDocument();
  });

  it("shows no card twice", async () => {
    vi.spyOn(hooks, "useApprovals").mockReturnValue({ data: [own], isPending: false } as never);
    page();
    await waitFor(() => expect(m.get).toHaveBeenCalledWith(LIST));
    await act(async () => {});
    expect(screen.getAllByRole("button", { name: /change Odoo/ })).toHaveLength(1);
  });

  it("asks nothing for somebody who may not use Oscar", async () => {
    m.may = false;
    page();
    await act(async () => {});
    expect(m.get).not.toHaveBeenCalledWith(LIST);
  });

  it("lets a card of a blocked system be refused, and only that", async () => {
    cards = [blocked];
    row = blocked;
    page();
    fireEvent.click(await screen.findByRole("button", { name: /administrators have blocked/ }));
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(/have blocked/);
    expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: /approve|allow/i })).toBeNull();
    expect(screen.queryByRole("link", { name: "Open the chat" })).toBeNull();
  });
});

describe("Oscar's panel", () => {
  it("lists an own card, decides it there and links to its chat", async () => {
    panel();
    fireEvent.click(await screen.findByRole("button", { name: /change Odoo/ }));
    expect(screen.getByRole("link", { name: "Open the chat" })).toHaveAttribute(
      "href",
      "/oscar?session=s1",
    );
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(m.post).toHaveBeenCalledTimes(1));
    expect(m.post.mock.calls[0][0]).toBe(`${LIST}/own-1/decision`);
  });

  it("counts it", async () => {
    vi.spyOn(copilotHooks, "useResponsibilities").mockReturnValue({ data: [] } as never);
    vi.spyOn(copilotHooks, "useCopilotDelegations").mockReturnValue({ data: [] } as never);
    vi.spyOn(copilotHooks, "useFollowups").mockReturnValue({ data: [] } as never);
    const { result } = renderHook(() => useCopilotWorkCount("oscar"), { wrapper });
    await waitFor(() => expect(result.current).toBe(1));
  });
});

describe("a decision made elsewhere", () => {
  const turn = () =>
    render(<TurnApprovalCards runId="r1" live={false} sessionId="s1" />, { wrapper });
  const decidedElsewhere = (status: string) => {
    cards = [];
    row = { ...own, status };
    act(() =>
      applyEvent(qc, { type: "approval.decided", data: { approval_id: own.id, status } } as never),
    );
  };

  it.each([
    ["approved", "Approved"],
    ["rejected", "Rejected"],
    ["expired", /No longer open/],
  ])("reaches the open chat by its event: %s", async (status, words) => {
    turn();
    await screen.findByRole("button", { name: "Approve" });
    decidedElsewhere(status);
    expect(await screen.findByText(words)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /approve|reject/i })).toBeNull();
  });

  it("reaches it without an event too, and then asks no more", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    turn();
    await screen.findByRole("button", { name: "Approve" });
    cards = [];
    row = { ...own, status: "rejected" };
    await act(() => vi.advanceTimersByTimeAsync(20_000));
    expect(screen.getByText("Rejected")).toBeInTheDocument();
    const asked = m.get.mock.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(120_000));
    expect(m.get.mock.calls.length).toBe(asked);
  });

  it("does not ask for ever for a card that is gone", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    turn();
    await screen.findByRole("button", { name: "Approve" });
    cards = [];
    row = { ...own, id: "another" };
    await act(() => vi.advanceTimersByTimeAsync(40_000));
    const asked = m.get.mock.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(120_000));
    expect(m.get.mock.calls.length).toBe(asked);
  });

  it("shows no longer what a block has hidden since", async () => {
    turn();
    const card = await screen.findByRole("region", { name: "This will be sent" });
    expect(within(card).getByText("Paid")).toBeInTheDocument();
    cards = [blocked];
    row = blocked;
    act(() => applyEvent(qc, { type: "approval.updated", data: {} } as never));
    expect(await screen.findByTestId("content-withheld")).toBeInTheDocument();
    expect(screen.queryByText("Paid")).toBeNull();
  });
});

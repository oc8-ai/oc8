import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

interface Link {
  id: string;
  channel: string;
  label: string;
  needsRelink?: boolean;
  receives?: boolean;
}

// Invented messengers: the page knows none by name.
const { requestLinkMock, revokeMock, endOwnMock, asked, canMock, bindings, own } = vi.hoisted(
  () => ({
    bindings: [] as Link[],
    own: [] as Link[],
    asked: {} as Record<string, boolean | undefined>,
    requestLinkMock: vi.fn(),
    revokeMock: vi.fn(),
    endOwnMock: vi.fn(),
    canMock: vi.fn(),
  }),
);

vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useAvailableChannels: () => ({
      data: [
        { id: "zz_unknown", label: "Zett Messenger", carriesContent: false },
        { id: "zz_other", label: "Other Messenger", carriesContent: true },
      ],
    }),
    // As the real one: switched off, it holds nothing.
    useOwnChannelLinks: (enabled = true) => ({ data: enabled ? own : undefined }),
    useEndOwnChannelLink: () => ({ mutate: endOwnMock, isPending: false }),
    useChannelBindings: (enabled?: boolean) => {
      asked.bindings = enabled;
      return { data: bindings };
    },
    useRequestChannelLink: () => ({ mutate: requestLinkMock, isPending: false }),
    useRevokeChannelBinding: () => ({ mutate: revokeMock, isPending: false }),
  };
});
vi.mock("@/lib/governance-hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/governance-hooks")>();
  return { ...actual, useCan: () => canMock };
});
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, get: vi.fn().mockResolvedValue({ enrolled: false }) } };
});
vi.mock("@/lib/push-notifications", () => ({
  isPushSupported: () => false,
  getPushSubscriptionStatus: vi.fn().mockResolvedValue(null),
  prefetchVapidKey: () => Promise.resolve(),
  subscribeToPush: vi.fn(),
  unsubscribeFromPush: vi.fn(),
}));

import { ProfilePage } from "@/routes/profile";

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ProfilePage />
    </QueryClientProvider>,
  );
}

describe("Profile page — approval channels", () => {
  beforeEach(() => {
    requestLinkMock.mockReset();
    revokeMock.mockReset();
    endOwnMock.mockReset();
    canMock.mockReset();
    own.splice(0, own.length, {
      id: "mine",
      channel: "zz_unknown",
      label: "Zett Messenger",
      receives: true,
    });
    bindings.splice(
      0,
      bindings.length,
      { id: "mine", channel: "zz_unknown", label: "Zett Messenger" },
      { id: "theirs", channel: "zz_other", label: "Other Messenger" },
    );
  });
  const holds = (...held: string[]) => canMock.mockImplementation((p: string) => held.includes(p));

  it("renders nothing for who has no right here and no link", () => {
    canMock.mockReturnValue(false);
    own.length = 0;
    renderPage();
    expect(screen.queryByText(/approval channels/i)).not.toBeInTheDocument();
  });

  it("lets who may no longer talk to Oscar see and end their own link, and nothing else", async () => {
    canMock.mockReturnValue(false);
    renderPage();
    const mine = await screen.findByRole("list", { name: "Your accounts" });
    expect(screen.queryByRole("button", { name: /^link /i })).not.toBeInTheDocument();
    expect(screen.queryByText(/write to Oscar there/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/whole organisation/i)).not.toBeInTheDocument();
    fireEvent.click(
      within(mine).getByRole("button", { name: "Remove the link with Zett Messenger" }),
    );
    expect(endOwnMock.mock.calls[0][0]).toBe("mine");
  });

  it("lets a plain member request a link code, under the name of the capa", async () => {
    holds("copilot:use");
    requestLinkMock.mockImplementation(
      (channel: string, opts: { onSuccess: (r: unknown) => void }) =>
        opts.onSuccess({ channel, code: "ABC123", expiresAt: "2026-01-01T00:00:00Z" }),
    );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Link Zett Messenger" }));
    expect(requestLinkMock.mock.calls[0][0]).toBe("zz_unknown");
    expect(await screen.findByText("ABC123")).toBeInTheDocument();
    expect(screen.getByText(/to the Zett Messenger bot/)).toBeInTheDocument();
  });

  it("shows a plain member their own accounts only, and lets them end one", async () => {
    holds("copilot:use");
    renderPage();
    const mine = await screen.findByRole("list", { name: "Your accounts" });
    expect(within(mine).getAllByRole("listitem")).toHaveLength(1);
    expect(mine).toHaveTextContent(/your notices and approvals arrive here/i);
    expect(mine).toHaveTextContent(/only a hint is sent there/i);
    // Neither shown nor asked for.
    expect(screen.queryByText(/whole organisation/i)).not.toBeInTheDocument();
    expect(asked.bindings).toBe(false);
    fireEvent.click(
      within(mine).getByRole("button", { name: "Remove the link with Zett Messenger" }),
    );
    expect(endOwnMock.mock.calls[0][0]).toBe("mine");
    expect(revokeMock).not.toHaveBeenCalled();
  });

  it("shows everybody's links to a channel:view holder, who may not end them", async () => {
    holds("channel:view");
    renderPage();
    const all = await screen.findByRole("list", { name: /whole organisation/i });
    expect(within(all).getAllByRole("listitem")).toHaveLength(2);
    expect(within(all).queryByRole("button")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^link /i })).not.toBeInTheDocument();
  });

  it("lets a channel:manage holder end anybody's", async () => {
    holds("channel:view", "channel:manage");
    renderPage();
    fireEvent.click(
      await screen.findByRole("button", { name: "Remove the link with Other Messenger" }),
    );
    expect(revokeMock.mock.calls[0][0]).toBe("theirs");
  });

  it("says which link was made in a group and has to be made again", async () => {
    holds("copilot:use", "channel:view");
    own.push({ id: "g", channel: "zz_other", label: "Other Messenger", needsRelink: true });
    bindings[1].needsRelink = true;
    renderPage();
    const notes = await screen.findAllByText(/not known to be a direct chat/i);
    expect(notes).toHaveLength(2);
    for (const note of notes) {
      expect(note.closest("li")).toHaveTextContent(/^Other Messenger/);
      expect(note.closest("li")).toHaveTextContent(/link it again in a direct chat/i);
    }
  });
});

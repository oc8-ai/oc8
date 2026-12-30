import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({
  mobile: false,
  sessions: [] as Array<{ id: string; agentId: string }>,
  linked: undefined as { id: string; agentId: string } | undefined,
  sent: [] as string[],
  workCount: 0,
  known: true,
  main: undefined as { id: string; agentId: string; main: boolean } | undefined,
  mainFailed: false,
  loadMain: vi.fn(),
}));

vi.mock("@tanstack/react-router", () => ({
  createFileRoute: () => (opts: unknown) => opts,
  useRouter: () => null,
  Link: ({ to, children, ...rest }: { to: string; children: React.ReactNode }) => (
    <a href={to} {...rest}>
      {children}
    </a>
  ),
}));
vi.mock("@/lib/conversation-api", () => ({
  useChatSession: (id: string | null) => ({ data: id ? m.linked : undefined }),
}));
vi.mock("@/lib/hooks", () => ({
  useAgent: (id: string) => ({ data: { id, name: "Stock agent" } }),
  useAuth: () => ({ data: m.known ? { memberId: "me" } : undefined, isError: false }),
}));
vi.mock("@/lib/copilot-work-count", () => ({ useCopilotWorkCount: () => m.workCount }));
vi.mock("@/lib/agent-builder-api", () => ({
  useAgentIdeas: () => ({
    data: [
      {
        key: "invoice_checker",
        title: { en: "Invoice checker", de: "Rechnungsprüfer" },
        subtitle: {
          en: "Checks open invoices every morning",
          de: "Prüft jeden Morgen offene Rechnungen",
        },
        prompt: {
          en: "/agent Set up an invoice checker.",
          de: "/agent Leg mir einen Rechnungsprüfer an.",
        },
      },
    ],
  }),
}));
vi.mock("@/hooks/use-mobile", () => ({ useIsMobile: () => m.mobile }));
vi.mock("@/lib/governance-hooks", () => ({
  useCallerCapabilities: () => null,
  useMay: () => () => true,
}));
vi.mock("@/lib/hooks-chat", () => ({
  useChatSessions: () => ({ data: m.sessions }),
  useMainSession: () => ({
    data: m.main,
    isError: m.mainFailed,
    isFetching: false,
    refetch: m.loadMain,
  }),
}));
vi.mock("@/lib/hooks-copilot", () => ({
  useCopilotProfile: () => ({
    data: {
      displayName: "Pip",
      avatar: { shape: "round", color: "indigo" },
      pausedAt: null,
      status: "waiting",
      activeCount: 3,
      agentId: "agent-1",
    },
  }),
  usePauseCopilot: () => ({ mutate: vi.fn(), isPending: false }),
  useResumeCopilot: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("@/components/conversation", () => ({
  Conversation: ({
    sessionId,
    isOscar,
    opening,
    onSessionChange,
    emptyState,
    temporary,
    promptStarters = [],
  }: {
    temporary?: boolean;
    opening?: boolean;
    sessionId: string | null;
    isOscar?: boolean;
    onSessionChange: (id: string) => void;
    emptyState?: React.ReactNode | ((send: (text: string) => void) => React.ReactNode);
    promptStarters?: { title: string; subtitle: string; prompt?: string }[];
  }) => (
    <div
      data-testid="chat"
      data-session={sessionId ?? ""}
      data-is-oscar={String(isOscar)}
      data-opening={String(opening)}
      data-temporary={String(temporary)}
    >
      <button type="button" onClick={() => onSessionChange("s-8")}>
        switch
      </button>
      {typeof emptyState === "function" ? emptyState((text) => m.sent.push(text)) : emptyState}
      {promptStarters.map((s) => (
        <button key={s.title} type="button" onClick={() => m.sent.push(s.prompt ?? s.title)}>
          {s.title}
        </button>
      ))}
    </div>
  ),
}));
vi.mock("@/components/conversation/copilot-sidebar", () => ({
  CopilotSidebar: ({
    onSelect,
    onStartTemporary,
  }: {
    onSelect: (id: string | null) => void;
    onStartTemporary: () => void;
  }) => (
    <nav aria-label="Chats">
      <button type="button" onClick={() => onSelect("s-sidebar")}>
        sidebar pick
      </button>
      <button type="button" onClick={() => onSelect(null)}>
        new chat
      </button>
      <button type="button" onClick={onStartTemporary}>
        temporary chat
      </button>
    </nav>
  ),
}));
vi.mock("@/components/copilot-work-panel", () => ({
  CopilotWorkPanel: ({ initialTab }: { initialTab?: string }) => (
    <div data-testid="work-panel" data-tab={initialTab ?? "activity"} />
  ),
}));

import { CopilotPhoneHeaderContext } from "@/components/copilot-phone-header";
import { leavesCopilotForHome } from "@/lib/mobile-shell";
import { CopilotPage } from "@/routes/oscar";

function wrap() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <CopilotPage />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  m.mobile = false;
  m.sessions = [];
  m.linked = undefined;
  m.sent = [];
  m.workCount = 0;
  m.main = undefined;
  m.mainFailed = false;
  m.loadMain.mockClear();
});

describe("CopilotPage", () => {
  it("tells the conversation it is Oscar's from the profile alone, with no assistant cache", () => {
    const qc = new QueryClient();
    expect(qc.getQueryData(["assistant"])).toBeUndefined();
    render(
      <QueryClientProvider client={qc}>
        <CopilotPage />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("chat")).toHaveAttribute("data-is-oscar", "true");
  });

  it("opens the Copilot's own session an /oscar?session= link names", () => {
    m.sessions = [{ id: "s-7", agentId: "agent-1" }];
    render(
      <QueryClientProvider client={new QueryClient()}>
        <CopilotPage initialSessionId="s-7" />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("chat")).toHaveAttribute("data-session", "s-7");
  });

  it("adopts a linked session it learns belongs to the Copilot", () => {
    m.linked = { id: "s-7", agentId: "agent-1" };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <CopilotPage initialSessionId="s-7" />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("chat")).toHaveAttribute("data-session", "s-7");
  });

  describe("without a chat in the address", () => {
    const main = { id: "s-main", agentId: "agent-1", main: true };
    const opened = vi.fn();
    const page = (props: React.ComponentProps<typeof CopilotPage> = {}) => (
      <QueryClientProvider client={new QueryClient()}>
        <CopilotPage navKey="k1" onSessionOpened={opened} {...props} />
      </QueryClientProvider>
    );
    const chat = () => screen.getByTestId("chat");
    beforeEach(() => opened.mockClear());

    it("opens the main conversation, and sends nothing before it is there", () => {
      const { rerender } = render(page());
      // Typed now, it would start another chat.
      expect(chat()).toHaveAttribute("data-opening", "true");
      m.main = main;
      rerender(page());
      expect(chat()).toHaveAttribute("data-session", "s-main");
      expect(chat()).toHaveAttribute("data-opening", "false");
      expect(opened).toHaveBeenLastCalledWith("s-main");
    });

    it("says that the main conversation did not load, and tries again", () => {
      m.mainFailed = true;
      const { rerender } = render(page());
      expect(screen.getByRole("alert")).toHaveTextContent(/could not be loaded/);
      // No new chat in its place: a question sent now would start one.
      expect(chat()).toHaveAttribute("data-session", "");
      expect(chat()).toHaveAttribute("data-opening", "true");
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
      expect(m.loadMain).toHaveBeenCalledTimes(1);
      m.mainFailed = false;
      m.main = main;
      rerender(page());
      expect(chat()).toHaveAttribute("data-session", "s-main");
      expect(screen.queryByRole("alert")).toBeNull();
    });

    it("leaves a new chat chosen after a failed load alone when it loads later", () => {
      m.mainFailed = true;
      const { rerender } = render(page());
      fireEvent.click(screen.getByRole("button", { name: "new chat" }));
      expect(screen.queryByRole("alert")).toBeNull();
      expect(chat()).toHaveAttribute("data-opening", "false");
      m.mainFailed = false;
      m.main = main;
      rerender(page({ navKey: "k2" }));
      expect(chat()).toHaveAttribute("data-session", "");
    });

    it.each(["new chat", "temporary chat"])("keeps a chosen %s over a later link", (name) => {
      m.main = main;
      const { rerender } = render(page());
      rerender(page({ initialSessionId: "s-main", navKey: "k2" }));
      fireEvent.click(screen.getByRole("button", { name }));
      rerender(page({ navKey: "k3" }));
      // The notification about a lesson, and the address without it again.
      rerender(page({ workTab: "notes", navKey: "k4" }));
      rerender(page({ navKey: "k5" }));
      expect(chat()).toHaveAttribute("data-session", "");
      expect(chat()).toHaveAttribute("data-opening", "false");
      expect(chat()).toHaveAttribute("data-temporary", String(name === "temporary chat"));
      // Once a chat was open again, the plain address means the main conversation.
      fireEvent.click(screen.getByRole("button", { name: "sidebar pick" }));
      rerender(page({ initialSessionId: "s-sidebar", navKey: "k6" }));
      expect(chat()).toHaveAttribute("data-session", "s-sidebar");
    });

    it("leaves New chat a new chat", () => {
      m.main = main;
      const { rerender } = render(page());
      rerender(page({ initialSessionId: "s-main", navKey: "k2" }));
      fireEvent.click(screen.getByRole("button", { name: "new chat" }));
      // The new key before the new address, then both.
      rerender(page({ initialSessionId: "s-main", navKey: "k3" }));
      rerender(page({ navKey: "k3" }));
      expect(chat()).toHaveAttribute("data-session", "");
      expect(chat()).toHaveAttribute("data-opening", "false");
    });

    it("does not take over once another chat was chosen meanwhile", () => {
      const { rerender } = render(page());
      fireEvent.click(screen.getByRole("button", { name: "sidebar pick" }));
      m.main = main;
      rerender(page({ initialSessionId: "s-sidebar", navKey: "k2" }));
      expect(chat()).toHaveAttribute("data-session", "s-sidebar");
    });

    it("leaves a chat named in the address, and a refused pin, alone", () => {
      m.main = main;
      m.sessions = [{ id: "s-7", agentId: "agent-1" }];
      const { unmount } = render(page({ initialSessionId: "s-7" }));
      expect(chat()).toHaveAttribute("data-session", "s-7");
      unmount();
      const handled = vi.fn();
      const { rerender } = render(page({ pin: "nonsense", onPinHandled: handled }));
      expect(handled).toHaveBeenCalledWith(null);
      rerender(page({ navKey: "k2", onPinHandled: handled }));
      expect(screen.getByText(/so this is a new chat/)).toBeInTheDocument();
      expect(chat()).toHaveAttribute("data-session", "");
    });
  });

  it("does not open another agent's conversation and links to that agent instead", () => {
    m.linked = { id: "s-9", agentId: "agent-2" };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <CopilotPage initialSessionId="s-9" />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("chat")).toHaveAttribute("data-session", "");
    expect(screen.getByText(/This chat belongs to/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Stock agent" })).toHaveAttribute(
      "href",
      "/agents/agent-2",
    );
  });

  it("re-selects the linked session when the same link is followed again", () => {
    m.sessions = [{ id: "s-7", agentId: "agent-1" }];
    const ui = (navKey: string) => (
      <QueryClientProvider client={new QueryClient()}>
        <CopilotPage initialSessionId="s-7" navKey={navKey} />
      </QueryClientProvider>
    );
    const { rerender } = render(ui("k1"));
    fireEvent.click(screen.getByRole("button", { name: "switch" }));
    expect(screen.getByTestId("chat")).toHaveAttribute("data-session", "s-8");
    // The address follows the switch first, as the route does.
    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <CopilotPage initialSessionId="s-8" navKey="k1b" />
      </QueryClientProvider>,
    );
    rerender(ui("k2"));
    expect(screen.getByTestId("chat")).toHaveAttribute("data-session", "s-7");
  });

  it("keeps a new chat empty while the address still names the old one", () => {
    // The router hands out the new navigation's key before its search, so for
    // one render the page sees a fresh key with the chat it just left.
    m.sessions = [{ id: "s-7", agentId: "agent-1" }];
    const ui = (session: string | undefined, navKey: string) => (
      <QueryClientProvider client={new QueryClient()}>
        <CopilotPage initialSessionId={session ?? null} navKey={navKey} />
      </QueryClientProvider>
    );
    const { rerender } = render(ui("s-7", "k1"));
    expect(screen.getByTestId("chat")).toHaveAttribute("data-session", "s-7");
    fireEvent.click(screen.getByRole("button", { name: "new chat" }));
    rerender(ui("s-7", "k2"));
    expect(screen.getByTestId("chat")).toHaveAttribute("data-session", "");
    rerender(ui(undefined, "k2"));
    expect(screen.getByTestId("chat")).toHaveAttribute("data-session", "");
  });

  it("puts the open chat back into an address that dropped it", () => {
    // The nav's "Copilot" link, or a lesson's `?work=notes` once handled,
    // lands on /copilot with no chat named while one stays open. Without the
    // chat in the address, Back from the flow editor or a reload opened the
    // greeting instead of the conversation.
    m.sessions = [{ id: "s-7", agentId: "agent-1" }];
    const opened = vi.fn();
    const ui = (session: string | undefined, navKey: string, work?: "notes") => (
      <QueryClientProvider client={new QueryClient()}>
        <CopilotPage
          initialSessionId={session ?? null}
          navKey={navKey}
          workTab={work}
          onSessionOpened={opened}
        />
      </QueryClientProvider>
    );
    const { rerender } = render(ui("s-7", "k1"));
    rerender(ui(undefined, "k2"));
    expect(screen.getByTestId("chat")).toHaveAttribute("data-session", "s-7");
    expect(opened).toHaveBeenLastCalledWith("s-7");
    // A `?work=` link is left to drop its own param first.
    opened.mockClear();
    rerender(ui(undefined, "k3", "notes"));
    expect(opened).not.toHaveBeenCalled();
    rerender(ui(undefined, "k4"));
    expect(opened).toHaveBeenLastCalledWith("s-7");
  });

  it("leads to Oscar's own page from the header", () => {
    wrap();
    expect(screen.getByRole("link", { name: "Oscar's settings" })).toHaveAttribute(
      "href",
      "/oscar/settings",
    );
  });

  it("desktop shows the persona header, the chat and the inline work panel", () => {
    m.workCount = 2;
    wrap();
    // The profile still carries an old custom name: the header says Oscar.
    expect(screen.getByText("Oscar")).toBeInTheDocument();
    expect(screen.queryByText("Pip")).toBeNull();
    expect(screen.getByTestId("chat")).toBeInTheDocument();
    expect(screen.getByTestId("work-panel").closest("aside")).not.toBeNull();
  });

  it("mobile hides the aside and opens the panel in a bottom sheet", () => {
    m.mobile = true;
    wrap();
    expect(screen.queryByTestId("work-panel")).toBeNull();
    const btn = screen.getByRole("button", { name: /Work/ });
    expect(btn).toHaveTextContent("3");
    fireEvent.click(btn);
    const panel = screen.getByTestId("work-panel");
    expect(panel.closest("aside")).toBeNull();
    expect(panel.closest('[role="dialog"]')).not.toBeNull();
  });

  describe("in the shell's phone header", () => {
    function inShell() {
      m.mobile = true;
      m.sessions = [{ id: "s-7", agentId: "agent-1" }];
      const slot = document.createElement("div");
      document.body.appendChild(slot);
      const newChat = { current: null as (() => void) | null };
      render(
        <QueryClientProvider client={new QueryClient()}>
          <CopilotPhoneHeaderContext.Provider value={{ claimed: true, slot, newChat }}>
            <CopilotPage initialSessionId="s-7" />
          </CopilotPhoneHeaderContext.Provider>
        </QueryClientProvider>,
      );
      return { slot, newChat };
    }

    it("draws no header of its own and fills the shell's slot instead", () => {
      const { slot } = inShell();
      expect(screen.queryByTestId("copilot-chat-header")).toBeNull();
      expect(slot.querySelector('nav[aria-label="Chats"]')).not.toBeNull();
      expect(screen.queryByText("Oscar")).toBeNull();
      expect(slot.querySelector('button[aria-label="More"]')).not.toBeNull();
    });

    it("leads to Oscar's own page from the menu", async () => {
      inShell();
      fireEvent.keyDown(screen.getByRole("button", { name: "More" }), { key: "Enter" });
      const item = await screen.findByRole("menuitem", { name: "Oscar's settings" });
      expect(item).toHaveAttribute("href", "/oscar/settings");
    });

    it("lets the header's New chat reset the open chat", () => {
      const { newChat } = inShell();
      expect(screen.getByTestId("chat")).toHaveAttribute("data-session", "s-7");
      act(() => newChat.current?.());
      expect(screen.getByTestId("chat")).toHaveAttribute("data-session", "");
    });

    it("keeps Pause and Work behind the menu", async () => {
      const { slot } = inShell();
      const more = slot.querySelector('button[aria-label="More"]') as HTMLElement;
      fireEvent.pointerDown(more, { button: 0, ctrlKey: false });
      expect(await screen.findByRole("menuitem", { name: "Pause" })).toBeInTheDocument();
      fireEvent.click(screen.getByRole("menuitem", { name: /Work/ }));
      expect(await screen.findByTestId("work-panel")).toBeInTheDocument();
    });
  });

  it("replaces the Chats picker with the sidebar and selects from it", () => {
    wrap();
    expect(screen.queryByTestId("picker")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "sidebar pick" }));
    expect(screen.getByTestId("chat")).toHaveAttribute("data-session", "s-sidebar");
  });

  it("replaces the address with the chat picked in the sidebar or created by the chat", () => {
    const opened = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <CopilotPage onSessionOpened={opened} />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "sidebar pick" }));
    expect(opened).toHaveBeenLastCalledWith("s-sidebar");
    fireEvent.click(screen.getByRole("button", { name: "switch" }));
    expect(opened).toHaveBeenLastCalledWith("s-8");
    expect(opened).toHaveBeenCalledTimes(2);
  });

  it("sends a prompt starter from the empty chat", () => {
    wrap();
    fireEvent.click(screen.getByRole("button", { name: "What is waiting on me?" }));
    expect(m.sent).toEqual(["What is waiting on me?"]);
  });

  it("puts agent ideas in front of the usual starters", () => {
    wrap();
    const buttons = screen.getAllByRole("button").map((b) => b.textContent);
    expect(buttons.indexOf("Invoice checker")).toBeLessThan(
      buttons.indexOf("Keep an eye on something for me"),
    );
    fireEvent.click(screen.getByText("Invoice checker"));
    expect(m.sent).toContain("/agent Set up an invoice checker.");
  });

  describe("work rail", () => {
    const toggle = () => screen.getByRole("button", { name: /work panel/i });

    it("a ?work=notes link (a Copilot lesson's notification) opens the panel on Notes", () => {
      const handled = vi.fn();
      render(
        <QueryClientProvider client={new QueryClient()}>
          <CopilotPage workTab="notes" onWorkHandled={handled} />
        </QueryClientProvider>,
      );
      const panel = screen.getByTestId("work-panel");
      expect(panel.closest("aside")).not.toBeNull();
      expect(panel).toHaveAttribute("data-tab", "notes");
      expect(toggle()).toHaveAttribute("aria-expanded", "true");
      expect(handled).toHaveBeenCalledTimes(1);
      // Opened for this visit only: the member's own choice is not changed.
      expect(window.localStorage.getItem("oc8-copilot-work-rail-me")).toBeNull();
    });

    it("the link opens it on a fresh page load, too, before the person is known", () => {
      m.known = false;
      const ui = (work?: "notes") => (
        <QueryClientProvider client={new QueryClient()}>
          <CopilotPage workTab={work} />
        </QueryClientProvider>
      );
      const { rerender } = render(ui("notes"));
      m.known = true;
      rerender(ui());
      expect(screen.getByTestId("work-panel")).toHaveAttribute("data-tab", "notes");
      expect(toggle()).toHaveAttribute("aria-expanded", "true");
    });

    it("on a phone the link opens the work sheet on Notes", () => {
      m.mobile = true;
      render(
        <QueryClientProvider client={new QueryClient()}>
          <CopilotPage workTab="notes" />
        </QueryClientProvider>,
      );
      const panel = screen.getByTestId("work-panel");
      expect(panel).toHaveAttribute("data-tab", "notes");
      expect(panel.closest('[role="dialog"]')).not.toBeNull();
      // In a row of its own: laid over the panel it hid the last tab.
      const close = screen.getByRole("button", { name: "Close" });
      expect(close.className).not.toContain("absolute");
      fireEvent.click(close);
      expect(screen.queryByTestId("work-panel")).toBeNull();
    });

    it("stays folded while there is nothing to show", () => {
      wrap();
      expect(screen.queryByTestId("work-panel")).toBeNull();
      expect(toggle()).toHaveAttribute("aria-expanded", "false");
      const rail = document.getElementById(toggle().getAttribute("aria-controls")!);
      expect(rail?.tagName).toBe("ASIDE");
      expect(rail).toHaveAttribute("data-state", "closed");
      expect(screen.queryByTestId("work-rail-count")).toBeNull();
    });

    it("opens by itself when the first item shows up, and stays open after", () => {
      const { rerender } = wrap();
      expect(screen.queryByTestId("work-panel")).toBeNull();
      m.workCount = 1;
      rerender(
        <QueryClientProvider client={new QueryClient()}>
          <CopilotPage />
        </QueryClientProvider>,
      );
      expect(screen.getByTestId("work-panel").closest("aside")).not.toBeNull();
      expect(toggle()).toHaveAttribute("aria-expanded", "true");
      m.workCount = 0;
      rerender(
        <QueryClientProvider client={new QueryClient()}>
          <CopilotPage />
        </QueryClientProvider>,
      );
      expect(screen.getByTestId("work-panel")).toBeInTheDocument();
    });

    it("remembers a member's own collapse, and new work does not reopen it", () => {
      m.workCount = 2;
      const first = wrap();
      fireEvent.click(toggle());
      expect(screen.queryByTestId("work-panel")).toBeNull();
      expect(toggle()).toHaveAttribute("aria-expanded", "false");
      expect(screen.getByTestId("work-rail-count")).toHaveTextContent("2");
      expect(toggle()).toHaveAccessibleName(/2/);
      expect(window.localStorage.getItem("oc8-copilot-work-rail-me")).toBe("closed");
      first.unmount();

      // Next visit, more work: still folded, count on the toggle.
      m.workCount = 5;
      wrap();
      expect(screen.queryByTestId("work-panel")).toBeNull();
      expect(screen.getByTestId("work-rail-count")).toHaveTextContent("5");
      fireEvent.click(toggle());
      expect(screen.getByTestId("work-panel")).toBeInTheDocument();
      expect(window.localStorage.getItem("oc8-copilot-work-rail-me")).toBe("open");
    });

    it("keeps working when storage throws", () => {
      const spy = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
        throw new Error("blocked");
      });
      const set = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new Error("blocked");
      });
      try {
        m.workCount = 1;
        wrap();
        expect(screen.getByTestId("work-panel")).toBeInTheDocument();
        fireEvent.click(toggle());
        expect(screen.queryByTestId("work-panel")).toBeNull();
      } finally {
        spy.mockRestore();
        set.mockRestore();
      }
    });
  });
});

describe("start page without copilot:use", () => {
  it("sends a member without the right home once the rights have loaded", () => {
    expect(leavesCopilotForHome(true, false)).toBe(true);
  });
  it("keeps the page while the rights load, and for a member with the right", () => {
    expect(leavesCopilotForHome(false, false)).toBe(false);
    expect(leavesCopilotForHome(true, true)).toBe(false);
  });
});

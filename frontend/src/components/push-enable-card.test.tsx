// The one-time "turn on notifications" card: only in the installed app, only
// while push is still to be decided; one tap subscribes.
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { renderToString } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { InstallHint } from "@/components/install-hint";
import { PUSH_CARD_DISMISSED_KEY, PushEnableCard } from "@/components/push-enable-card";
import { LanguageProvider } from "@/lib/i18n";

const push = vi.hoisted(() => ({
  supported: true,
  status: vi.fn(),
  subscribe: vi.fn(),
}));
vi.mock("@/lib/push-notifications", () => ({
  isPushSupported: () => push.supported,
  getPushSubscriptionStatus: push.status,
  prefetchVapidKey: () => Promise.resolve(),
  subscribeToPush: push.subscribe,
}));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }));
vi.mock("sonner", () => ({ toast }));

const IPHONE =
  "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1";

function device({ standalone = true, permission = "default" } = {}) {
  vi.stubGlobal(
    "matchMedia",
    vi.fn((query: string) => ({
      matches: query.includes("display-mode: standalone")
        ? standalone
        : query.includes("max-width: 767px"),
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })),
  );
  vi.stubGlobal("Notification", { permission });
  vi.spyOn(navigator, "userAgent", "get").mockReturnValue(IPHONE);
}

const settle = () => act(() => new Promise<void>((r) => setTimeout(r, 0)));
const card = () => screen.queryByRole("complementary");

beforeEach(() => {
  window.localStorage.clear();
  push.supported = true;
  push.status.mockReset().mockResolvedValue(null);
  push.subscribe.mockReset().mockResolvedValue(undefined);
  toast.success.mockClear();
  toast.error.mockClear();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("PushEnableCard", () => {
  it("shows in the installed app when push is still undecided", async () => {
    device();
    render(<PushEnableCard />);
    expect(await screen.findByText("Turn on notifications")).toBeInTheDocument();
    expect(screen.getByText("So you see approvals and questions right away.")).toBeInTheDocument();
  });

  it("speaks German with du", async () => {
    device();
    window.localStorage.setItem("oc8-lang", "de");
    render(
      <LanguageProvider>
        <PushEnableCard />
      </LanguageProvider>,
    );
    expect(await screen.findByText("Benachrichtigungen aktivieren")).toBeInTheDocument();
    expect(
      screen.getByText("Damit du Freigaben und Rückfragen sofort siehst."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Aktivieren" })).toBeInTheDocument();
  });

  it.each([
    ["not installed", () => device({ standalone: false })],
    ["permission denied", () => device({ permission: "denied" })],
    ["permission granted", () => device({ permission: "granted" })],
    [
      "framed",
      () => {
        device();
        vi.spyOn(window, "top", "get").mockReturnValue({} as Window);
      },
    ],
    [
      "dismissed before",
      () => {
        device();
        window.localStorage.setItem(PUSH_CARD_DISMISSED_KEY, "1");
      },
    ],
    [
      "push unsupported",
      () => {
        device();
        push.supported = false;
      },
    ],
    [
      "already subscribed",
      () => {
        device();
        push.status.mockResolvedValue({ endpoint: "https://push.example/1" });
      },
    ],
  ])("stays hidden when %s", async (_name, setup) => {
    setup();
    render(<PushEnableCard />);
    // Let the subscription lookup settle before asserting absence.
    await settle();
    expect(card()).not.toBeInTheDocument();
  });

  it("subscribes on one tap, then hides with a success toast", async () => {
    device();
    render(<PushEnableCard />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(card()).not.toBeInTheDocument());
    expect(push.subscribe).toHaveBeenCalledTimes(1);
    expect(toast.success).toHaveBeenCalled();
  });

  it("hides when the person denies the browser's prompt", async () => {
    device();
    push.subscribe.mockRejectedValue(new Error("permission-denied"));
    render(<PushEnableCard />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(card()).not.toBeInTheDocument());
    expect(toast.success).not.toHaveBeenCalled();
  });

  it("stays on another failure, with an error toast", async () => {
    device();
    push.subscribe.mockRejectedValue(new Error("boom"));
    render(<PushEnableCard />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(card()).toBeInTheDocument();
  });

  it("hides with the server's message when push is not configured", async () => {
    device();
    push.subscribe.mockRejectedValue(new Error("push-not-configured"));
    render(<PushEnableCard />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(card()).not.toBeInTheDocument());
    expect(toast.error).toHaveBeenCalledWith(
      "Push notifications aren't configured on this server yet.",
    );
  });

  it("is gone for good after the close button", async () => {
    device();
    const first = render(<PushEnableCard />);
    fireEvent.click(await screen.findByRole("button", { name: "Dismiss" }));
    expect(card()).not.toBeInTheDocument();
    expect(window.localStorage.getItem(PUSH_CARD_DISMISSED_KEY)).not.toBeNull();
    first.unmount();
    render(<PushEnableCard />);
    await settle();
    expect(card()).not.toBeInTheDocument();
  });

  it("never shows together with the install hint", async () => {
    for (const standalone of [true, false]) {
      device({ standalone });
      const view = render(
        <>
          <InstallHint />
          <PushEnableCard />
        </>,
      );
      await settle();
      expect(screen.queryAllByRole("complementary")).toHaveLength(1);
      view.unmount();
    }
  });

  it("is compact above the Copilot chat", async () => {
    device();
    render(<PushEnableCard compact />);
    expect(await screen.findByText("Turn on notifications")).toBeInTheDocument();
    expect(screen.queryByText("So you see approvals and questions right away.")).toBeNull();
  });
});

describe("server rendering", () => {
  it("renders nothing and reads no browser API", () => {
    const matchMedia = vi.fn(() => {
      throw new Error("matchMedia read during render");
    });
    vi.stubGlobal("matchMedia", matchMedia);
    const getItem = vi.spyOn(Storage.prototype, "getItem");
    expect(renderToString(<PushEnableCard />)).toBe("");
    expect(renderToString(<InstallHint />)).toBe("");
    expect(getItem).not.toHaveBeenCalled();
  });
});

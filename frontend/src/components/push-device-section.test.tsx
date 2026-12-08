// "Push on this device" on the profile: one clear state at a time.
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { PushDeviceSection } from "@/components/push-device-section";

const push = vi.hoisted(() => ({
  supported: true,
  status: vi.fn(),
  subscribe: vi.fn(),
  unsubscribe: vi.fn(),
}));
vi.mock("@/lib/push-notifications", () => ({
  isPushSupported: () => push.supported,
  getPushSubscriptionStatus: push.status,
  prefetchVapidKey: () => Promise.resolve(),
  subscribeToPush: push.subscribe,
  unsubscribeFromPush: push.unsubscribe,
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

const IPHONE =
  "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1";
const CHROME =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36";

function device({ ua = CHROME, standalone = false, permission = "default" } = {}) {
  vi.stubGlobal(
    "matchMedia",
    vi.fn((query: string) => ({
      matches: query.includes("display-mode: standalone") && standalone,
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })),
  );
  vi.stubGlobal("Notification", { permission });
  vi.spyOn(navigator, "userAgent", "get").mockReturnValue(ua);
  Object.defineProperty(navigator, "maxTouchPoints", { configurable: true, value: 0 });
}

beforeEach(() => {
  push.supported = true;
  push.status.mockReset().mockResolvedValue(null);
  push.subscribe.mockReset().mockResolvedValue(undefined);
  push.unsubscribe.mockReset().mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("PushDeviceSection", () => {
  it("off: offers to turn it on, and a tap subscribes", async () => {
    device();
    render(<PushDeviceSection />);
    expect(screen.getByText("Push on this device")).toBeInTheDocument();
    push.status.mockResolvedValue({ endpoint: "e" });
    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    expect(await screen.findByText("Active")).toBeInTheDocument();
    expect(push.subscribe).toHaveBeenCalledTimes(1);
  });

  it("active: says so, and turning off unsubscribes", async () => {
    device();
    const sub = { endpoint: "e" };
    push.status.mockResolvedValue(sub);
    render(<PushDeviceSection />);
    expect(await screen.findByText("Active")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Turn off" }));
    await waitFor(() => expect(push.unsubscribe).toHaveBeenCalledWith(sub));
    await waitFor(() => expect(screen.queryByText("Active")).not.toBeInTheDocument());
    expect(screen.getByRole("button", { name: "Turn on" })).toBeInTheDocument();
  });

  it("blocked: explains how to allow it again, with no button", async () => {
    device({ permission: "denied" });
    render(<PushDeviceSection />);
    expect(
      await screen.findByText("Allow oc8 again in the browser or in the system settings."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("blocked with a leftover subscription: still offers to turn it off", async () => {
    device({ permission: "denied" });
    push.status.mockResolvedValue({ endpoint: "e" });
    render(<PushDeviceSection />);
    const off = await screen.findByRole("button", { name: "Turn off" });
    expect(off).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(off);
    await waitFor(() => expect(push.unsubscribe).toHaveBeenCalled());
  });

  it("turns blocked when the person denies the prompt", async () => {
    device();
    push.subscribe.mockRejectedValue(new Error("permission-denied"));
    render(<PushDeviceSection />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    expect(
      await screen.findByText("Allow oc8 again in the browser or in the system settings."),
    ).toBeInTheDocument();
  });

  it("iPhone not installed: asks to add oc8 to the Home Screen first", async () => {
    device({ ua: IPHONE });
    push.supported = false;
    render(<PushDeviceSection />);
    expect(
      await screen.findByText("Add oc8 to your Home Screen first (Share → Add to Home Screen)."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("iPhone installed: works like any browser", async () => {
    device({ ua: IPHONE, standalone: true });
    render(<PushDeviceSection />);
    expect(await screen.findByRole("button", { name: "Turn on" })).toBeInTheDocument();
  });

  it("unsupported: says the browser cannot", async () => {
    device();
    push.supported = false;
    render(<PushDeviceSection />);
    expect(
      await screen.findByText("This browser does not support notifications."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("speaks German with du", async () => {
    device({ permission: "denied" });
    window.localStorage.setItem("oc8-lang", "de");
    const { LanguageProvider } = await import("@/lib/i18n");
    render(
      <LanguageProvider>
        <PushDeviceSection />
      </LanguageProvider>,
    );
    expect(
      await screen.findByText(
        "Im Browser oder in den Systemeinstellungen für oc8 wieder erlauben.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Push auf diesem Gerät")).toBeInTheDocument();
  });
});

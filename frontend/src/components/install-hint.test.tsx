// The one-time hint to install oc8 on a phone: shown once, never when already
// installed or framed, gone for good after it is dismissed.
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { INSTALL_HINT_DISMISSED_KEY, InstallHint } from "@/components/install-hint";
import { LanguageProvider } from "@/lib/i18n";

const IPHONE =
  "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1";
const IPAD_AS_MAC =
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15";
const ANDROID =
  "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36";

const SAFARI_MAC =
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15";
const CHROME_MAC =
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36";
const EDGE_WIN =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0";
const FIREFOX_MAC =
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:121.0) Gecko/20100101 Firefox/121.0";

const DESKTOP_EN =
  "Install oc8 as an app: its own window, quick to reach from your dock or taskbar";
const DOCK_EN =
  "Use oc8 as an app: its own window, quick to reach from your Dock. Choose File → Add to Dock.";

const IOS_EN = "Tap Share → Add to Home Screen to get notifications.";
const IOS_DE = "Tippe auf Teilen → Zum Home-Bildschirm, damit du Benachrichtigungen bekommst.";

/** A device: its width, user agent, touch points and whether oc8 runs as
 *  the installed app. */
function device({
  width = 390,
  ua = IPHONE,
  touch = 5,
  standalone = false,
}: { width?: number; ua?: string; touch?: number; standalone?: boolean } = {}) {
  vi.stubGlobal(
    "matchMedia",
    vi.fn((query: string) => ({
      matches: query.includes("display-mode: standalone")
        ? standalone
        : query.includes("max-width: 767px")
          ? width < 768
          : false,
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })),
  );
  vi.spyOn(navigator, "userAgent", "get").mockReturnValue(ua);
  Object.defineProperty(navigator, "maxTouchPoints", { configurable: true, value: touch });
}

function renderHint() {
  return render(<InstallHint />);
}

beforeEach(() => {
  window.localStorage.clear();
});

afterEach(() => {
  cleanup();
  // The held prompt lives in the module: dropped, so no test sees another's.
  window.dispatchEvent(new Event("appinstalled"));
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  window.localStorage.clear();
});

describe("InstallHint", () => {
  it("shows the iOS steps once on a phone and is gone for good after dismissal", () => {
    device();
    const first = renderHint();
    expect(screen.getByText(IOS_EN)).toBeInTheDocument();
    // iOS has no install prompt to offer: only the steps.
    expect(screen.queryByRole("button", { name: "Install" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(IOS_EN)).not.toBeInTheDocument();
    expect(window.localStorage.getItem(INSTALL_HINT_DISMISSED_KEY)).not.toBeNull();

    first.unmount();
    renderHint();
    expect(screen.queryByText(IOS_EN)).not.toBeInTheDocument();
  });

  it("speaks German with du", async () => {
    device();
    window.localStorage.setItem("oc8-lang", "de");
    render(
      <LanguageProvider>
        <InstallHint />
      </LanguageProvider>,
    );
    expect(await screen.findByText(IOS_DE)).toBeInTheDocument();
  });

  it("knows an iPad that reports itself as a Mac by its touch screen", () => {
    device({ ua: IPAD_AS_MAC, touch: 5, width: 700 });
    renderHint();
    expect(screen.getByText(IOS_EN)).toBeInTheDocument();
  });

  it("does not show in the installed app", () => {
    device({ standalone: true });
    renderHint();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
  });

  it("does not show in iOS's installed app (navigator.standalone)", () => {
    device();
    Object.defineProperty(navigator, "standalone", { configurable: true, value: true });
    try {
      renderHint();
      expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
    } finally {
      delete (navigator as Navigator & { standalone?: boolean }).standalone;
    }
  });

  it("does not show inside a frame", () => {
    device();
    vi.spyOn(window, "top", "get").mockReturnValue({} as Window);
    renderHint();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
  });

  it("shows nothing on other browsers until they offer to install", () => {
    device({ ua: ANDROID, touch: 5 });
    renderHint();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
  });

  it("offers the browser's install prompt once it was offered, then never again", async () => {
    device({ ua: ANDROID, touch: 5 });
    const prompt = vi.fn(() => Promise.resolve());
    const event = Object.assign(new Event("beforeinstallprompt", { cancelable: true }), {
      prompt,
      userChoice: Promise.resolve({ outcome: "accepted" as const }),
    });
    const first = renderHint();
    act(() => {
      window.dispatchEvent(event);
    });
    // Held back from the browser's own banner while the hint offers it.
    expect(event.defaultPrevented).toBe(true);
    expect(screen.getByText("Install oc8 on your phone to get notifications.")).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Install" }));
    });
    expect(prompt).toHaveBeenCalledOnce();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();

    first.unmount();
    renderHint();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
  });

  it("leaves the browser's own install UI alone where the hint cannot show", () => {
    for (const setup of [
      () => device({ standalone: true, ua: ANDROID }),
      () => {
        device({ ua: ANDROID });
        vi.spyOn(window, "top", "get").mockReturnValue({} as Window);
      },
      () => {
        device({ ua: ANDROID });
        window.localStorage.setItem(INSTALL_HINT_DISMISSED_KEY, "1");
      },
    ]) {
      setup();
      const event = installPrompt(vi.fn(() => Promise.resolve()));
      const view = renderHint();
      act(() => {
        window.dispatchEvent(event);
      });
      expect(event.defaultPrevented).toBe(false);
      expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
      view.unmount();
      vi.restoreAllMocks();
      window.localStorage.clear();
    }
  });

  it("goes away even when the browser refuses to show its prompt", async () => {
    device({ ua: ANDROID });
    const prompt = vi.fn(() => Promise.reject(new Error("prompt already used")));
    const event = installPrompt(prompt);
    renderHint();
    act(() => {
      window.dispatchEvent(event);
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Install" }));
    });
    expect(prompt).toHaveBeenCalledOnce();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
    expect(window.localStorage.getItem(INSTALL_HINT_DISMISSED_KEY)).not.toBeNull();
  });
});

describe("InstallHint on the desktop", () => {
  it("offers Chromium's install prompt in a button, held back from its own banner", async () => {
    for (const ua of [CHROME_MAC, EDGE_WIN]) {
      device({ width: 1280, ua, touch: 0 });
      const prompt = vi.fn(() => Promise.resolve());
      const event = installPrompt(prompt);
      const view = renderHint();
      expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
      act(() => {
        window.dispatchEvent(event);
      });
      expect(event.defaultPrevented).toBe(true);
      expect(screen.getByText(DESKTOP_EN)).toBeInTheDocument();

      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Install" }));
      });
      expect(prompt).toHaveBeenCalledOnce();
      expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
      expect(window.localStorage.getItem(INSTALL_HINT_DISMISSED_KEY)).not.toBeNull();
      view.unmount();
      vi.restoreAllMocks();
      window.localStorage.clear();
    }
  });

  it("speaks German with du", async () => {
    device({ width: 1280, ua: CHROME_MAC, touch: 0 });
    window.localStorage.setItem("oc8-lang", "de");
    render(
      <LanguageProvider>
        <InstallHint />
      </LanguageProvider>,
    );
    act(() => {
      window.dispatchEvent(installPrompt(vi.fn(() => Promise.resolve())));
    });
    expect(
      await screen.findByText(
        "Installiere oc8 als App – eigenes Fenster, schnell im Dock oder in der Taskleiste",
      ),
    ).toBeInTheDocument();
  });

  it("tells Safari on a Mac to add it to the Dock, and can be dismissed for good", () => {
    device({ width: 1280, ua: SAFARI_MAC, touch: 0 });
    const first = renderHint();
    expect(screen.getByText(DOCK_EN)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Install" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(DOCK_EN)).not.toBeInTheDocument();
    first.unmount();
    renderHint();
    expect(screen.queryByText(DOCK_EN)).not.toBeInTheDocument();
  });

  it("shows nothing in Firefox, nor in Chrome until it offers to install", () => {
    for (const ua of [FIREFOX_MAC, CHROME_MAC]) {
      device({ width: 1280, ua, touch: 0 });
      const view = renderHint();
      expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
      view.unmount();
      vi.restoreAllMocks();
    }
  });

  it("does not take an iPad for a Mac, nor an old Safari for a new one", () => {
    device({ width: 1280, ua: IPAD_AS_MAC, touch: 5 });
    renderHint();
    expect(screen.queryByText(DOCK_EN)).not.toBeInTheDocument();
    cleanup();
    vi.restoreAllMocks();
    device({
      width: 1280,
      ua: SAFARI_MAC.replace("Version/17.4", "Version/16.6"),
      touch: 0,
    });
    renderHint();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
  });

  it("does not show installed, framed or dismissed", () => {
    device({ width: 1280, ua: SAFARI_MAC, touch: 0, standalone: true });
    let view = renderHint();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
    view.unmount();
    vi.restoreAllMocks();

    device({ width: 1280, ua: SAFARI_MAC, touch: 0 });
    vi.spyOn(window, "top", "get").mockReturnValue({} as Window);
    view = renderHint();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
    view.unmount();
    vi.restoreAllMocks();

    device({ width: 1280, ua: SAFARI_MAC, touch: 0 });
    window.localStorage.setItem(INSTALL_HINT_DISMISSED_KEY, "1");
    renderHint();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
  });
});

/** The event Chromium fires when it would offer to install the app. */
function installPrompt(prompt: () => Promise<void>) {
  return Object.assign(new Event("beforeinstallprompt", { cancelable: true }), {
    prompt,
    userChoice: Promise.resolve({ outcome: "dismissed" as const }),
  });
}

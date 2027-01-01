import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { get, patch, can } = vi.hoisted(() => ({ get: vi.fn(), patch: vi.fn(), can: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, get, patch } };
});
vi.mock("@/lib/governance-hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/governance-hooks")>();
  return { ...actual, useCan: () => can };
});

import { NotificationSettings } from "@/components/notification-settings";
import { type CopilotProfileDTO, useReportTimezone } from "@/lib/hooks-copilot";
import { browserTimezone } from "@/lib/timezones";

const LINKS = [
  { id: "1", channel: "zz_unknown", label: "Zett Messenger" },
  { id: "2", channel: "zz_other", label: "Other Messenger" },
];

function wrapped(ui: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{ui}</QueryClientProvider>;
}

beforeEach(() => {
  get.mockReset();
  patch.mockReset().mockImplementation(async (_path: string, change: object) => ({ ...change }));
  can.mockReset().mockReturnValue(true);
});

describe("the messenger for notices and approvals", () => {
  function shown(links: typeof LINKS, channel: string | null) {
    get.mockImplementation(async (path: string) =>
      path === "/channels/mine" ? links : path === "/copilot/profile" ? { channel } : [],
    );
    render(wrapped(<NotificationSettings />));
  }
  const choice = () => screen.queryByRole("combobox", { name: /messenger for notices/i });

  it("offers the linked ones, and the last used", async () => {
    shown(LINKS, null);
    await waitFor(() => expect(choice()).toBeInTheDocument());
    expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
      "The one I used last",
      "Zett Messenger",
      "Other Messenger",
    ]);
    fireEvent.change(choice()!, { target: { value: "zz_other" } });
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith("/copilot/profile", { channel: "zz_other" }),
    );
    await waitFor(() => expect(choice()).toHaveValue("zz_other"));
    await waitFor(() => expect(choice()).toBeEnabled());
    fireEvent.change(choice()!, { target: { value: "" } });
    await waitFor(() =>
      expect(patch).toHaveBeenLastCalledWith("/copilot/profile", { channel: null }),
    );
  });

  it("is not there with one messenger, which needs no choice", async () => {
    shown(LINKS.slice(0, 1), null);
    await waitFor(() => expect(get).toHaveBeenCalledWith("/channels/mine"));
    await waitFor(() => expect(screen.getAllByRole("switch")[0]).toBeEnabled());
    expect(choice()).not.toBeInTheDocument();
  });

  it("says so when the chosen one is no longer linked", async () => {
    shown(LINKS.slice(0, 1), "zz_other");
    expect(await screen.findByText("zz_other (no longer linked)")).toBeInTheDocument();
    expect(choice()).toHaveValue("zz_other");
  });

  it("asks nothing for who may not talk to Oscar", async () => {
    can.mockReturnValue(false);
    shown(LINKS, null);
    await waitFor(() => expect(screen.getAllByRole("switch")[0]).toBeEnabled());
    expect(choice()).not.toBeInTheDocument();
    expect(get).not.toHaveBeenCalledWith("/channels/mine");
  });
});

describe("the member's time zone", () => {
  function Reporter({ timezone }: { timezone?: string | null }) {
    useReportTimezone({ timezone } as CopilotProfileDTO);
    return null;
  }

  it("is sent when another one is stored, once", async () => {
    const view = render(wrapped(<Reporter />));
    expect(patch).not.toHaveBeenCalled();
    view.rerender(wrapped(<Reporter timezone={null} />));
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith("/copilot/profile", { timezone: browserTimezone() }),
    );
    // Another device named another one since.
    view.rerender(wrapped(<Reporter timezone="Mars/Olympus" />));
    expect(patch).toHaveBeenCalledTimes(1);
  });

  it("is not sent when it is the one stored", () => {
    render(wrapped(<Reporter timezone={browserTimezone()} />));
    expect(patch).not.toHaveBeenCalled();
  });
});

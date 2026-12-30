import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { get, patch, post, granted, rights } = vi.hoisted(() => ({
  get: vi.fn(),
  patch: vi.fn(),
  post: vi.fn(),
  granted: { current: new Set<string>() as Set<string> | null },
  rights: { failed: false },
}));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { get, patch, post } };
});
vi.mock("@/lib/governance-hooks", () => ({
  useMay: () => (p: string) => granted.current?.has(p) ?? false,
  useCan: () => (p: string) => granted.current?.has(p) ?? true,
  useGovernance: () => ({ data: granted.current ? {} : undefined, isError: rights.failed }),
}));
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({
      children,
      to,
      search,
      ...rest
    }: {
      children: ReactNode;
      to: string;
      search?: Record<string, string>;
    }) => (
      <a
        href={
          search && Object.keys(search).length > 0 ? `${to}?${new URLSearchParams(search)}` : to
        }
        {...rest}
      >
        {children}
      </a>
    ),
  };
});

import { OscarSettingsPage } from "@/components/oscar/settings-page";

const PROFILE = {
  displayName: "Oscar",
  status: "ready",
  activeCount: 0,
  pausedAt: null,
  agentId: "a1",
  channel: null as string | null,
  channelLabel: null as string | null,
  timezone: "Europe/Lisbon" as string | null,
};
const system = (name: string, label: string, more = {}) => ({
  name,
  label,
  toolKey: name,
  kind: "credential",
  available: true,
  ...more,
});
const login = (integration: string, more = {}) => ({
  id: integration,
  integration,
  kind: "credential",
  owner: "me",
  status: "ok",
  ...more,
});
const link = (channel: string, label: string, more = {}) => ({
  id: channel,
  channel,
  label,
  needsRelink: false,
  receives: false,
  ...more,
});

let data: Record<string, unknown>;
beforeEach(() => {
  granted.current = new Set(["copilot:use", "connection:own"]);
  rights.failed = false;
  data = {
    "/copilot/profile": { ...PROFILE },
    "/connections/integrations": [],
    "/connections/mine": [],
    "/channels/mine": [],
    "/channels": [],
    "/copilot/notes": [],
  };
  get.mockReset().mockImplementation(async (path: string) => {
    if (!(path in data)) throw new Error(`asked for ${path}`);
    return data[path];
  });
  patch.mockReset().mockImplementation(async (_path: string, change: object) => ({
    ...PROFILE,
    ...change,
  }));
  post.mockReset().mockResolvedValue({ ...PROFILE });
});

function shown() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <OscarSettingsPage />
    </QueryClientProvider>,
  );
}
const part = (name: string) => screen.findByRole("region", { name });
const choice = () => screen.findByRole("combobox", { name: "Messenger for notices and approvals" });

describe("Oscar's page", () => {
  it("names the person's own systems and says what is wrong with one", async () => {
    data["/connections/integrations"] = [
      system("zz_unknown", "Zz Unknown"),
      system("zz_shut", "Zz Shut", { blocked: true }),
      system("zz_old", "Zz Old"),
      system("zz_none", "Zz None"),
    ];
    data["/connections/mine"] = [
      login("zz_unknown"),
      login("zz_shut"),
      login("zz_old", { status: "failed" }),
    ];
    shown();
    const systems = await part("Your systems");
    const row = async (label: string) =>
      (await within(systems).findByText(label)).closest("li") as HTMLElement;
    expect(await row("Zz Unknown")).toHaveTextContent("Connected");
    expect(await row("Zz Shut")).toHaveTextContent(/blocked by your administrators/i);
    const again = within(await row("Zz Old")).getByRole("link", { name: /Connect Zz Old again/ });
    expect(again).toHaveAttribute("href", "/connections?connect=zz_old");
    expect(within(systems).queryByText("Zz None")).toBeNull();
    expect(within(systems).getByRole("link", { name: "Connect" })).toHaveAttribute(
      "href",
      "/connections",
    );
  });

  it("chooses the messenger and takes the choice back", async () => {
    data["/channels/mine"] = [
      link("zz_unknown", "Zett Messenger", { receives: true }),
      link("zz_other", "Other Messenger"),
    ];
    shown();
    const box = await choice();
    expect(
      within(box)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["The one I used last", "Zett Messenger", "Other Messenger"]);
    expect(await screen.findByText(/arrive on Zett Messenger/)).toBeInTheDocument();
    fireEvent.change(box, { target: { value: "zz_other" } });
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith("/copilot/profile", { channel: "zz_other" }),
    );
    await waitFor(() => expect(box).toBeEnabled());
    fireEvent.change(box, { target: { value: "" } });
    await waitFor(() =>
      expect(patch).toHaveBeenLastCalledWith("/copilot/profile", { channel: null }),
    );
  });

  it("calls the chosen messenger by its name when it is no longer linked", async () => {
    data["/copilot/profile"] = { ...PROFILE, channel: "zz_gone", channelLabel: "Gone Messenger" };
    shown();
    expect(within(await choice()).getByText("Gone Messenger (no longer linked)")).toBeTruthy();
    expect(screen.queryByText(/zz_gone/)).toBeNull();
  });

  it("says that only a hint arrives, and whose setting that is", async () => {
    data["/channels/mine"] = [link("zz_unknown", "Zett Messenger", { receives: true })];
    data["/channels"] = [{ id: "zz_unknown", label: "Zett Messenger", carriesContent: false }];
    shown();
    const by = await part("Report by");
    expect(await within(by).findByText(/only a hint/i)).toHaveTextContent(/administrator/i);
  });

  it("says that it does not know what arrives when that could not be loaded", async () => {
    data["/channels/mine"] = [link("zz_unknown", "Zett Messenger", { receives: true })];
    delete data["/channels"];
    shown();
    const by = await part("Report by");
    expect(await within(by).findByText(/whether text or only a hint/i)).toBeInTheDocument();
  });

  it("offers no choice and no dead switch without a messenger", async () => {
    shown();
    const by = await part("Report by");
    expect(await within(by).findByText(/no messenger linked/i)).toBeInTheDocument();
    expect(within(by).getByRole("link")).toHaveAttribute("href", "/profile");
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.queryByRole("switch")).toBeNull();
  });

  it("counts the notes that hold, one of a blocked system too, and those that wait, and leads to them", async () => {
    data["/copilot/notes"] = [
      { id: "1", content: "Likes tea", status: "approved" },
      { id: "2", content: "", hidden: "blocked", status: "approved" },
      { id: "3", content: "old", status: "approved", archived: true },
      { id: "4", content: "new", status: "pending" },
      { id: "5", content: "over", status: "approved", expiresAt: "2020-01-01T00:00:00Z" },
    ];
    shown();
    const notes = await part("What Oscar remembers");
    const to = await within(notes).findByRole("link", { name: "See 2 notes" });
    expect(to).toHaveAttribute("href", "/oscar?work=notes");
    expect(notes).toHaveTextContent("1 proposal waits for you");
    expect(notes).not.toHaveTextContent("Likes tea");
  });

  it("pauses him, leads to the main conversation and says what he may do", async () => {
    shown();
    fireEvent.click(await screen.findByRole("button", { name: "Pause" }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/copilot/pause", {}));
    expect(screen.getByRole("link", { name: "Open the conversation" })).toHaveAttribute(
      "href",
      "/oscar",
    );
    expect(await part("What Oscar may do")).toHaveTextContent(
      /reads and prepares.*only with your yes/i,
    );
  });

  it.each([
    ["Europe/Lisbon", "Europe/Lisbon"],
    [null, "your organisation's"],
  ])("says which time zone counts (%s)", async (timezone, text) => {
    data["/copilot/profile"] = { ...PROFILE, timezone };
    shown();
    await waitFor(async () => expect(await part("Time zone")).toHaveTextContent(text));
  });

  it("says that the rights could not be loaded, and how to try again", () => {
    granted.current = null;
    rights.failed = true;
    shown();
    expect(screen.getByRole("alert")).toHaveTextContent(/could not be loaded.*try again/i);
  });

  it("names nothing that does not exist yet", async () => {
    const { container } = shown();
    await part("Time zone");
    expect(container.textContent).not.toMatch(
      /proactive|quiet time|reports a day|activity|model|budget|automatic/i,
    );
  });

  it("asks for nothing of the systems without the right to connect any", async () => {
    granted.current = new Set(["copilot:use"]);
    shown();
    await part("Report by");
    expect(screen.queryByRole("region", { name: "Your systems" })).toBeNull();
    expect(get).not.toHaveBeenCalledWith("/connections/mine");
  });

  it("asks for nothing at all without the right to talk to him", async () => {
    granted.current = new Set(["connection:own"]);
    shown();
    expect(screen.getByText(/your role does not include/i)).toBeInTheDocument();
    expect(get).not.toHaveBeenCalled();
  });

  it("says that something could not be loaded instead of claiming there is none", async () => {
    delete data["/connections/mine"];
    delete data["/copilot/notes"];
    delete data["/channels/mine"];
    shown();
    await waitFor(() => expect(screen.getAllByText(/could not be loaded/i)).toHaveLength(3));
    expect(screen.queryByText(/no messenger linked/i)).toBeNull();
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { get, put, post, granted } = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
  granted: { current: new Set<string>() },
}));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { get, put, post } };
});
vi.mock("@/lib/governance-hooks", () => ({
  useMay: () => (p: string) => granted.current.has(p),
}));
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({ children, to }: { children: ReactNode; to: string }) => <a href={to}>{children}</a>,
  };
});

import { CopilotAdminSettings, DecideByLinking } from "@/components/copilot-admin-settings";

let systems: { toolKey: string; label: string; blocked: boolean; blockedBy?: string[] }[];
let members: object[];
beforeEach(() => {
  granted.current = new Set([
    "settings:manage",
    "copilot:use",
    "channel:view",
    "member:view",
    "member:manage",
  ]);
  systems = [
    { toolKey: "By hand", label: "By hand", blocked: false },
    { toolKey: "zz_unknown", label: "Zz Unknown", blocked: true },
  ];
  members = [
    { id: "m1", subject: "ada", displayName: "Ada", allDepartmentsByLinking: true },
    { id: "m2", subject: "ben", displayName: "Ben", allDepartments: true },
  ];
  get.mockReset().mockImplementation(async (path: string) => {
    if (path === "/settings/copilot/systems") return systems;
    if (path === "/channels")
      return [
        { id: "zz_a", label: "Zett Messenger", carriesContent: false },
        { id: "zz_b", label: "Other Messenger", carriesContent: true },
      ];
    if (path.startsWith("/members")) return { items: members, totalCount: members.length };
    throw new Error(`asked for ${path}`);
  });
  put.mockReset().mockImplementation(async (_path: string, one: (typeof systems)[0]) => {
    systems = systems.map((s) => (s.toolKey === one.toolKey ? { ...s, ...one } : s));
    return systems;
  });
  post.mockReset().mockResolvedValue({});
});

function shown(ui: ReactNode = <CopilotAdminSettings />) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("the administrator's settings for Oscar", () => {
  it("says which entry blocks a system that goes by another name now", async () => {
    systems = [
      { toolKey: "By hand", label: "By hand", blocked: true, blockedBy: [] },
      { toolKey: "Free", label: "Free", blocked: false, blockedBy: ["By hand"] },
    ];
    shown();
    expect(await screen.findByText(/Blocked by the entry “By hand”/)).toBeInTheDocument();
    expect(screen.getAllByText(/Blocked by the entry/)).toHaveLength(1);
  });

  it("lists every system by its label and blocks one only after saying what that does", async () => {
    shown();
    const byHand = await screen.findByRole("switch", { name: "Block By hand" });
    expect(byHand).not.toBeChecked();
    expect(screen.getByRole("switch", { name: "Block Zz Unknown" })).toBeChecked();
    fireEvent.click(byHand);
    const asked = await screen.findByRole("alertdialog");
    expect(asked).toHaveTextContent(/own logins/);
    expect(asked).toHaveTextContent(/answers.*notes/);
    expect(asked).toHaveTextContent(/second connection/);
    expect(put).not.toHaveBeenCalled();
    fireEvent.click(within(asked).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(put).not.toHaveBeenCalled();
    fireEvent.click(byHand);
    fireEvent.click(await screen.findByRole("button", { name: "Block" }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("/settings/copilot/systems", {
        toolKey: "By hand",
        blocked: true,
      }),
    );
    await waitFor(() => expect(byHand).toBeChecked());
  });

  it("opens a system again without a question", async () => {
    shown();
    const one = await screen.findByRole("switch", { name: "Block Zz Unknown" });
    fireEvent.click(one);
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("/settings/copilot/systems", {
        toolKey: "zz_unknown",
        blocked: false,
      }),
    );
    await waitFor(() => expect(one).not.toBeChecked());
  });

  it("says per messenger whether text or a hint arrives, with no switch of its own", async () => {
    shown();
    const hint = (await screen.findByText("Zett Messenger")).closest("li") as HTMLElement;
    expect(hint).toHaveTextContent(/only a hint/i);
    expect(within(hint).queryByRole("switch")).toBeNull();
    const text = screen.getByText("Other Messenger").closest("li") as HTMLElement;
    expect(text).toHaveTextContent(/text, up to the level/i);
    expect(screen.getByRole("link", { name: /setup of a messenger/i })).toHaveAttribute(
      "href",
      "/capas",
    );
  });

  it("asks for switches, names and nothing anybody wrote", async () => {
    shown();
    await screen.findByText("Ada");
    await screen.findByText("Zett Messenger");
    const asked = get.mock.calls.map(([path]) => String(path).split("?")[0]);
    expect(new Set(asked)).toEqual(new Set(["/settings/copilot/systems", "/channels", "/members"]));
  });

  it("asks nothing for who may not manage the settings", () => {
    granted.current = new Set(["settings:view", "member:view", "channel:view"]);
    const { container } = shown();
    expect(container).toBeEmptyDOMElement();
    expect(get).not.toHaveBeenCalled();
  });

  it("does not say there are no systems when they could not be loaded", async () => {
    get.mockRejectedValue(new Error("down"));
    shown();
    expect(await screen.findByText(/systems could not be loaded/i)).toBeInTheDocument();
    expect(await screen.findByText(/messengers could not be loaded/i)).toBeInTheDocument();
  });

  it("says that it is loading", () => {
    get.mockImplementation(() => new Promise(() => {}));
    shown();
    expect(screen.getByText("Loading…")).toBeInTheDocument();
  });

  it("shows what is there now when a change was refused", async () => {
    shown();
    const one = await screen.findByRole("switch", { name: "Block Zz Unknown" });
    // Somebody else has opened it meanwhile, and its system is gone.
    systems = systems.slice(0, 1);
    put.mockRejectedValue(new Error("no such system"));
    fireEvent.click(one);
    await waitFor(() =>
      expect(screen.queryByRole("switch", { name: "Block Zz Unknown" })).toBeNull(),
    );
    expect(screen.getByRole("switch", { name: "Block By hand" })).toBeInTheDocument();
  });
});

describe("who decides everywhere through an old link", () => {
  it("names them alone and takes it back by the member's own route", async () => {
    shown(<DecideByLinking />);
    const list = await screen.findByRole("list");
    expect(within(list).queryByText("Ben")).toBeNull();
    fireEvent.click(within(list).getByRole("button", { name: "Take back from Ada" }));
    fireEvent.click(await screen.findByRole("button", { name: "Take back" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/members", {
        subject: "ada",
        displayName: "",
        allDepartments: false,
      }),
    );
  });

  it.each([[true], [false]])(
    "says that not everybody was looked at (somebody found: %s)",
    async (found) => {
      if (!found) members = members.slice(1);
      get.mockResolvedValue({ items: members, totalCount: 1500 });
      shown(<DecideByLinking />);
      expect(await screen.findByText(/only the first 1000 users/i)).toBeInTheDocument();
      expect(screen.queryByText("Ada") !== null).toBe(found);
    },
  );

  it.each([[true], [false]])(
    "says until when linking gave it (somebody found: %s)",
    async (found) => {
      if (!found) members = members.slice(1);
      get.mockResolvedValue({ items: members, totalCount: 1500 });
      shown(<DecideByLinking />);
      expect(
        await screen.findByText(/^Before version 0\.92\.0, linking a messenger gave this right\./),
      ).toBeInTheDocument();
    },
  );

  it("says so when the users could not be loaded", async () => {
    get.mockRejectedValue(new Error("down"));
    shown(<DecideByLinking />);
    expect(await screen.findByRole("alert")).toHaveTextContent(/users could not be loaded/i);
  });

  it("is not there when nobody does", async () => {
    members = members.slice(1);
    const { container } = shown(<DecideByLinking />);
    await waitFor(() => expect(get).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });

  it("offers no button to who may only look", async () => {
    granted.current = new Set(["member:view"]);
    shown(<DecideByLinking />);
    expect(await screen.findByText("Ada")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });
});

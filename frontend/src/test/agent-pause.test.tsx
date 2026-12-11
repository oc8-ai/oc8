// A real pause (agent control design §2): the agent page's header offers
// "Pausieren" / "Fortsetzen" to whoever may change the agent, the button
// follows the server's `paused`, and a budget pause says how to lift it.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { get, post, toastError } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  toastError: vi.fn(),
}));
vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: { get, post, put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  };
});
vi.mock("@tanstack/react-router", async (orig) => ({
  ...(await orig<typeof import("@tanstack/react-router")>()),
  Link: ({ children }: { children: ReactNode }) => <a href="/">{children}</a>,
  useNavigate: () => vi.fn(),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: toastError } }));

import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";
import { Route } from "@/routes/agents.$id";

const AGENT_ID = "01a20fd0-6d65-728e-b216-1a0b220ce5b0";

const AGENT = {
  id: AGENT_ID,
  name: "Pia",
  role: "Mail assistant",
  llm: "",
  provider: "",
  status: "waiting_for_task",
  paused: false,
  pauseReason: null as string | null,
  tools: [],
  lastAction: "",
  lastRun: "",
  tasksToday: 0,
  guardrails: [],
  schedule: "",
  avatarColor: "#000",
  departmentId: "dept-1",
  modelConfigId: null,
  isLead: false,
  mission: "",
  departmentName: "Ops",
  effectiveTools: {},
  departmentFrameTools: {},
  narrowingTools: {},
  runtimeRef: null,
  currentRunId: null,
  temperature: null,
  maxTokens: null,
  effort: null,
  extra: null,
};

const MANAGER = {
  callerRole: "org_admin",
  callerPermissions: ["agent:view", "agent:manage", "run:view"],
  seats: [],
};
const VIEWER = { callerRole: "member", callerPermissions: ["agent:view"], seats: [] };

let agent = { ...AGENT };
let governance: object = MANAGER;

function serve() {
  get.mockImplementation((path: string) => {
    if (path === `/agents/${AGENT_ID}`) return Promise.resolve(agent);
    if (path === "/governance") return Promise.resolve(governance);
    return Promise.resolve([]);
  });
}

async function openPage() {
  vi.spyOn(Route, "useParams").mockReturnValue({ id: AGENT_ID } as never);
  vi.spyOn(Route, "useSearch").mockReturnValue({ tab: "overview" } as never);
  const Page = Route.options.component as () => ReactNode;
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <LanguageProvider>
      <QueryClientProvider client={qc}>
        <Page />
      </QueryClientProvider>
    </LanguageProvider>,
  );
  expect((await screen.findAllByText("Pia")).length).toBeGreaterThan(0);
}

let errors: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  window.localStorage.setItem("oc8-lang", "de");
  agent = { ...AGENT };
  governance = MANAGER;
  get.mockReset();
  post.mockReset();
  toastError.mockReset();
  serve();
  errors = vi.spyOn(console, "error").mockImplementation(() => undefined);
});
afterEach(() => {
  window.localStorage.removeItem("oc8-lang");
  errors.mockRestore();
  vi.restoreAllMocks();
});

describe("Pausieren / Fortsetzen in the agent header", () => {
  it("pauses the agent and then offers Fortsetzen", async () => {
    post.mockImplementation(() => {
      agent = { ...agent, status: "paused", paused: true, pauseReason: "manual" };
      return Promise.resolve(agent);
    });
    await openPage();
    fireEvent.click(await screen.findByRole("button", { name: "Pausieren" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(`/agents/${AGENT_ID}/lifecycle`, { action: "pause" }),
    );
    expect(await screen.findByRole("button", { name: "Fortsetzen" })).toBeInTheDocument();
  });

  it("resumes a paused agent", async () => {
    agent = { ...AGENT, status: "paused", paused: true, pauseReason: "manual" };
    post.mockImplementation(() => {
      agent = { ...agent, status: "waiting_for_task", paused: false, pauseReason: null };
      return Promise.resolve(agent);
    });
    await openPage();
    fireEvent.click(await screen.findByRole("button", { name: "Fortsetzen" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(`/agents/${AGENT_ID}/lifecycle`, { action: "start" }),
    );
    expect(await screen.findByRole("button", { name: "Pausieren" })).toBeInTheDocument();
  });

  it("says that only the budget lifts a budget pause", async () => {
    agent = { ...AGENT, status: "paused", paused: true, pauseReason: "budget" };
    post.mockRejectedValue(
      new ApiError(JSON.stringify({ error: "budget_paused" }), 409, {
        detail: { error: "budget_paused", message: "…" },
      }),
    );
    await openPage();
    fireEvent.click(await screen.findByRole("button", { name: "Fortsetzen" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Der Agent ist wegen des Budgets pausiert — erhöhe das Budget, um ihn fortzusetzen.",
      ),
    );
  });

  it("offers a new agent that is merely stopped Pausieren, not Fortsetzen", async () => {
    // A new agent's "stopped" shows as paused, but nothing paused it.
    agent = { ...AGENT, status: "paused", paused: false };
    await openPage();
    expect(await screen.findByRole("button", { name: "Pausieren" })).toBeInTheDocument();
  });

  it("offers neither to someone who may not change the agent", async () => {
    governance = VIEWER;
    await openPage();
    await waitFor(() => expect(get).toHaveBeenCalledWith("/governance"));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByRole("button", { name: "Pausieren" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Fortsetzen" })).toBeNull();
  });
});

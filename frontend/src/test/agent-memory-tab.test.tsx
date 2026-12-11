// The agent page's Memory tab, opened by the link of an "agent_learned" /
// "agent_lesson_proposed" notification (`/agents/{id}?tab=memory`): the
// "Aus Ergebnissen lernen" switch, the proposed lessons and the notes, and
// the actions on them go to the agent's memory routes.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<typeof import("@/lib/api")>()), api }));
vi.mock("@tanstack/react-router", async (orig) => ({
  ...(await orig<typeof import("@tanstack/react-router")>()),
  Link: ({ children }: { children: ReactNode }) => <a href="/">{children}</a>,
  useNavigate: () => vi.fn(),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { Route } from "@/routes/agents.$id";

const AGENT_ID = "01a20fd0-6d65-728e-b216-1a0b220ce5b0";

const AGENT = {
  id: AGENT_ID,
  name: "Pia",
  role: "Mail assistant",
  llm: "",
  provider: "",
  status: "idle",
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
  departmentName: "Sales",
  effectiveTools: {},
  departmentFrameTools: {},
  narrowingTools: {},
  runtimeRef: null,
  currentRunId: null,
  temperature: null,
  maxTokens: null,
  effort: null,
  extra: null,
  learnFromOutcomes: true,
};

const GOVERNANCE = {
  callerRole: "org_admin",
  callerPermissions: ["agent:view", "agent:manage", "department:manage", "run:view"],
  seats: [],
};

const RECORDS = [
  {
    id: "rec-proposal",
    content: "Get a second sign-off before refunds over 500 EUR.",
    status: "pending",
    createdAt: "2026-12-10T10:00:00Z",
    writtenBy: "w",
    origin: "learned",
    reason: "A refund was rejected by finance.",
    sourceRunId: "run-9",
    archived: false,
  },
  {
    id: "rec-learned",
    content: "Ask for the order number first.",
    status: "approved",
    createdAt: "2026-12-09T10:00:00Z",
    writtenBy: "w",
    origin: "learned",
    reason: "The answer had no order number.",
    sourceRunId: "run-7",
    archived: false,
  },
];

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  for (const fn of Object.values(api)) fn.mockReset();
  api.get.mockImplementation((path: string) => {
    if (path === `/agents/${AGENT_ID}`) return Promise.resolve(AGENT);
    if (path === "/governance") return Promise.resolve(GOVERNANCE);
    if (path === `/agents/${AGENT_ID}/memory`) return Promise.resolve({ records: RECORDS });
    return Promise.resolve([]);
  });
  vi.spyOn(console, "error").mockImplementation(() => undefined);
});

afterEach(() => vi.restoreAllMocks());

async function openMemoryTab() {
  vi.spyOn(Route, "useParams").mockReturnValue({ id: AGENT_ID } as never);
  vi.spyOn(Route, "useSearch").mockReturnValue({ tab: "memory" } as never);
  const Page = Route.options.component as () => ReactNode;
  render(<Page />, { wrapper });
}

describe("the agent page's Memory tab", () => {
  it("is what ?tab=memory opens, with the switch, the proposal and the lessons", async () => {
    await openMemoryTab();
    expect(await screen.findByText("Ask for the order number first.")).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Learn from outcomes" })).toBeChecked();
    const proposals = screen.getByRole("region", { name: "Proposals" });
    expect(within(proposals).getByText(RECORDS[0].content)).toBeInTheDocument();
  });

  it("accepts a proposal and rewords a lesson through the agent's memory routes", async () => {
    api.post.mockResolvedValue(RECORDS[0]);
    api.patch.mockResolvedValue(RECORDS[1]);
    await openMemoryTab();
    const proposals = await screen.findByRole("region", { name: "Proposals" });
    fireEvent.click(within(proposals).getByRole("button", { name: "Accept" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`/agents/${AGENT_ID}/memory/rec-proposal/accept`),
    );

    const lesson = screen.getByText("Ask for the order number first.").closest("li") as HTMLElement;
    fireEvent.click(within(lesson).getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Memory" }), {
      target: { value: "Always ask for the order number first." },
    });
    fireEvent.click(within(lesson).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(api.patch).toHaveBeenCalledWith(`/agents/${AGENT_ID}/memory/rec-learned`, {
        content: "Always ask for the order number first.",
      }),
    );
  });

  it("switches the agent's learning off", async () => {
    api.put.mockResolvedValue({ ...AGENT, learnFromOutcomes: false });
    await openMemoryTab();
    fireEvent.click(await screen.findByRole("switch", { name: "Learn from outcomes" }));
    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith(`/agents/${AGENT_ID}/learning`, { enabled: false }),
    );
  });
});

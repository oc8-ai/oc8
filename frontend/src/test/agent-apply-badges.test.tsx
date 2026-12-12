// Visible versioning (agent control design §4): every settings panel on the
// agent page says when a change takes effect -- at once, or once a version is
// published. Skills and knowledge apply at once and are recorded with the
// next version.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: { get, post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  };
});
vi.mock("@tanstack/react-router", async (orig) => ({
  ...(await orig<typeof import("@tanstack/react-router")>()),
  Link: ({ children }: { children: ReactNode }) => <a href="/">{children}</a>,
  useNavigate: () => vi.fn(),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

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
  mission: "Answer mail.",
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
  webSearch: true,
  sharedAsTemplate: false,
};
const GOVERNANCE = {
  callerRole: "org_admin",
  callerPermissions: ["agent:view", "agent:manage", "run:view", "agent_version:publish"],
  seats: [],
};

const NOW = "Wirkt sofort";
const PUBLISH = "Wird beim Veröffentlichen aktiv";
const RECORDED = "Wirkt sofort · wird mit der nächsten Version festgehalten";

function serve() {
  get.mockImplementation((path: string) => {
    if (path === `/agents/${AGENT_ID}`) return Promise.resolve(AGENT);
    if (path === "/governance") return Promise.resolve(GOVERNANCE);
    if (path.startsWith(`/agents/${AGENT_ID}/tests`)) {
      return Promise.resolve({
        available: true,
        cases: [],
        latestSuite: null,
        draftSuite: null,
        gate: "warn",
        mayChangeGate: true,
        publishAllowed: true,
        blockReason: null,
      });
    }
    if (path.includes("/instructions/history")) {
      return Promise.resolve({ revisions: [], totalCount: 0, nextBeforeSeq: null });
    }
    if (path === `/agents/${AGENT_ID}/guardrails`) {
      return Promise.resolve({
        basic: "ausgewogen",
        rules: [],
        actions: [],
        adminRows: [],
        mayEdit: true,
        internalDomains: [],
      });
    }
    if (path.startsWith(`/agents/${AGENT_ID}/draft-status`)) {
      return Promise.resolve({ dirty: false, changedFields: [], currentVersionNo: 1 });
    }
    return Promise.resolve([]);
  });
}

async function openTab(tab: string) {
  vi.spyOn(Route, "useParams").mockReturnValue({ id: AGENT_ID } as never);
  vi.spyOn(Route, "useSearch").mockReturnValue({ tab } as never);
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

/** The badge of the panel whose heading is `heading`. */
async function badgeOf(heading: string | RegExp): Promise<string> {
  const h = await screen.findByRole("heading", { name: heading });
  let el: HTMLElement | null = h;
  while (el && !within(el).queryByTestId("apply-badge")) el = el.parentElement;
  if (!el) throw new Error(`no badge near ${String(heading)}`);
  return within(el).getAllByTestId("apply-badge")[0].textContent ?? "";
}

let errors: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
  window.localStorage.setItem("oc8-lang", "de");
  get.mockReset();
  serve();
  errors = vi.spyOn(console, "error").mockImplementation(() => undefined);
});
afterEach(() => {
  window.localStorage.removeItem("oc8-lang");
  errors.mockRestore();
  vi.restoreAllMocks();
});

describe("when a setting takes effect", () => {
  it("badges each panel of the configuration tab", async () => {
    await openTab("config");
    expect(await badgeOf("Rolle")).toBe(PUBLISH);
    expect(await badgeOf("Websuche")).toBe(PUBLISH);
    expect(await badgeOf("Vorlage")).toBe(NOW);
    expect(await badgeOf("Zugewiesenes LLM")).toBe(PUBLISH);
    expect(await badgeOf("Laufzeitumgebung")).toBe(PUBLISH);
    expect(await badgeOf("Zeitplan / Auslöser")).toBe(NOW);
    expect(await badgeOf(/Wer überwacht das Denken/)).toBe(NOW);
    expect(await screen.findByText(RECORDED)).toBeInTheDocument();
  });

  it("badges the instructions as published and their files as immediate", async () => {
    await openTab("instructions");
    expect(await badgeOf("Anweisungen")).toBe(PUBLISH);
    expect(await badgeOf("Angehängte Dateien")).toBe(NOW);
  });

  it("badges rules and tools as published", async () => {
    await openTab("guardrails");
    expect(await badgeOf("Verbindungen")).toBe(PUBLISH);
    // "Was darf er?" (the rules) and the connections the agent uses.
    expect(await screen.findAllByText(PUBLISH)).toHaveLength(2);
  });

  it("badges skills as immediate and recorded with the next version", async () => {
    await openTab("skills");
    expect(await badgeOf("Zugewiesene Skills")).toBe(RECORDED);
  });

  it("badges the test gate as immediate", async () => {
    await openTab("tests");
    expect(await screen.findByText(NOW)).toBeInTheDocument();
  });

  it("badges the learning switch on the memory tab as immediate", async () => {
    await openTab("memory");
    const sw = await screen.findByRole("switch", { name: "Aus Ergebnissen lernen" });
    let el: HTMLElement | null = sw;
    while (el && !within(el).queryByTestId("apply-badge")) el = el.parentElement;
    expect(el && within(el).getByTestId("apply-badge").textContent).toBe(NOW);
  });

  it("says a new name takes effect at once while renaming", async () => {
    await openTab("overview");
    fireEvent.click(screen.getByTitle("Agent umbenennen"));
    expect(screen.getByText(NOW)).toBeInTheDocument();
  });
});

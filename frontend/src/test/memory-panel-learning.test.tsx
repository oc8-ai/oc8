// An agent's memory tab, now that agents learn from outcomes: each note says
// where it came from (Gelernt / Vom Agenten / Manuell), a learned one says why
// and links to the run it came from, notes can be reworded, deleted and
// restored from "Archiviert", proposed lessons wait under "Vorschläge" for
// Übernehmen / Verwerfen, and the "Aus Ergebnissen lernen" switch sits on top.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const lang = vi.hoisted(() => ({ current: "de" as "de" | "en" }));
vi.mock("@/lib/i18n", async (orig) => ({
  ...(await orig<typeof import("@/lib/i18n")>()),
  useT: () => (en: string, de?: string) => (lang.current === "de" ? (de ?? en) : en),
}));

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  api,
}));

vi.mock("@tanstack/react-router", async (orig) => ({
  ...(await orig<typeof import("@tanstack/react-router")>()),
  Link: ({
    children,
    params,
    search,
  }: {
    children: ReactNode;
    params: { id: string };
    search: { tab: string; runId: string };
  }) => <a href={`/agents/${params.id}?tab=${search.tab}&runId=${search.runId}`}>{children}</a>,
  useNavigate: () => vi.fn(),
}));

const may = vi.hoisted(() => ({ settingsManage: true }));
vi.mock("@/lib/governance-hooks", async (orig) => ({
  ...(await orig<typeof import("@/lib/governance-hooks")>()),
  useMay: () => (permission: string) => permission === "settings:manage" && may.settingsManage,
}));

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { AgentLearningSwitch } from "@/components/agent-learning-switch";
import { MemoryPanel } from "@/components/memory-panel";
import { LearningSetting } from "@/components/settings/learning-setting";
import { ApiError } from "@/lib/api";
import type { MemoryRecord } from "@/lib/hooks";

const HELP =
  "Wenn ein Lauf abgelehnt, korrigiert oder schlecht bewertet wird, zieht der Agent daraus eine Lehre und merkt sie sich. Du siehst jede Lehre hier und kannst sie ändern oder löschen.";

function record(over: Partial<MemoryRecord>): MemoryRecord {
  return {
    id: "r",
    content: "",
    status: "approved",
    createdAt: "2026-12-10T10:00:00Z",
    writtenBy: "w",
    origin: "agent",
    archived: false,
    ...over,
  };
}

const LEARNED = record({
  id: "r-learned",
  content: "Ask for the order number before quoting a delivery date.",
  origin: "learned",
  reason: "The answer quoted a date without an order number.",
  sourceRunId: "run-7",
});
const NOTED = record({ id: "r-agent", content: "Customer prefers email.", origin: "agent" });
const MANUAL = record({ id: "r-manual", content: "Sign mails with Team Nord.", origin: "manual" });
const ARCHIVED = record({
  id: "r-archived",
  content: "Use the old price list.",
  origin: "learned",
  archived: true,
});
const PROPOSAL = record({
  id: "r-proposal",
  content: "Get a second sign-off before refunds over 500 EUR.",
  origin: "learned",
  status: "pending",
  reason: "A refund was rejected by finance.",
  sourceRunId: "run-9",
});

const handlers = {
  onDelete: vi.fn(),
  onEdit: vi.fn(),
  onRestore: vi.fn(),
  onAccept: vi.fn(),
  onReject: vi.fn(),
};

function renderPanel(records: MemoryRecord[], mayManage = true) {
  return render(
    <MemoryPanel
      records={records}
      isLoading={false}
      mayManage={mayManage}
      busyId={null}
      emptyLabel="Leer"
      runAgentId="a1"
      {...handlers}
    />,
  );
}

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  lang.current = "de";
  may.settingsManage = true;
  for (const fn of [...Object.values(handlers), ...Object.values(api)]) fn.mockReset();
});

afterEach(() => vi.clearAllMocks());

describe("MemoryPanel", () => {
  it("marks each note with where it came from", () => {
    renderPanel([LEARNED, NOTED, MANUAL]);
    const item = (text: string) => screen.getByText(text).closest("li") as HTMLElement;
    expect(within(item(LEARNED.content)).getByText("Gelernt")).toBeInTheDocument();
    expect(within(item(NOTED.content)).getByText("Vom Agenten")).toBeInTheDocument();
    expect(within(item(MANUAL.content)).getByText("Manuell")).toBeInTheDocument();
  });

  it("says in English where a note came from", () => {
    lang.current = "en";
    renderPanel([LEARNED, NOTED, MANUAL]);
    expect(screen.getByText("Learned")).toBeInTheDocument();
    expect(screen.getByText("By the agent")).toBeInTheDocument();
    expect(screen.getByText("Manual")).toBeInTheDocument();
  });

  it("shows why a lesson was learned and links to the run it came from", () => {
    renderPanel([LEARNED]);
    expect(
      screen.getByText(/The answer quoted a date without an order number\./),
    ).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "aus diesem Lauf" });
    expect(link).toHaveAttribute("href", "/agents/a1?tab=livelog&runId=run-7");
  });

  it("saves a reworded note", async () => {
    handlers.onEdit.mockResolvedValue(undefined);
    renderPanel([LEARNED]);
    fireEvent.click(screen.getByRole("button", { name: "Bearbeiten" }));
    const box = screen.getByRole("textbox");
    expect(box).toHaveValue(LEARNED.content);
    fireEvent.change(box, { target: { value: "Ask for the order number first." } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(handlers.onEdit).toHaveBeenCalledWith("r-learned", "Ask for the order number first.");
    await waitFor(() => expect(screen.queryByRole("textbox")).toBeNull());
  });

  it("says why a lesson worded too long was not saved, and keeps the text", async () => {
    handlers.onEdit.mockRejectedValue(new ApiError("a lesson is at most 300 characters", 422));
    renderPanel([LEARNED]);
    fireEvent.click(screen.getByRole("button", { name: "Bearbeiten" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "x".repeat(400) } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByText("Eine Lehre hat höchstens 300 Zeichen.")).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveValue("x".repeat(400));
  });

  it("deletes a note", () => {
    renderPanel([NOTED]);
    fireEvent.click(screen.getByRole("button", { name: "Löschen" }));
    expect(handlers.onDelete).toHaveBeenCalledWith("r-agent");
  });

  it("keeps archived notes in a collapsed section and restores one", () => {
    renderPanel([NOTED, ARCHIVED]);
    expect(screen.queryByText(ARCHIVED.content)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Archiviert/ }));
    expect(screen.getByText(ARCHIVED.content)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Wiederherstellen" }));
    expect(handlers.onRestore).toHaveBeenCalledWith("r-archived");
  });

  it("lists proposals first, with Übernehmen and Verwerfen", () => {
    renderPanel([NOTED, PROPOSAL]);
    const section = screen.getByRole("region", { name: "Vorschläge" });
    expect(within(section).getByText(PROPOSAL.content)).toBeInTheDocument();
    expect(within(section).getByText(/A refund was rejected by finance\./)).toBeInTheDocument();
    expect(within(section).getByRole("link", { name: "aus diesem Lauf" })).toHaveAttribute(
      "href",
      "/agents/a1?tab=livelog&runId=run-9",
    );
    // Before the active notes.
    expect(
      section.compareDocumentPosition(screen.getByText(NOTED.content)) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    fireEvent.click(within(section).getByRole("button", { name: "Übernehmen" }));
    expect(handlers.onAccept).toHaveBeenCalledWith("r-proposal");
    fireEvent.click(within(section).getByRole("button", { name: "Verwerfen" }));
    expect(handlers.onReject).toHaveBeenCalledWith("r-proposal");
  });

  it("has no Vorschläge section without proposals", () => {
    renderPanel([NOTED]);
    expect(screen.queryByRole("region", { name: "Vorschläge" })).toBeNull();
  });

  it("offers no changes to someone who may not edit the agent", () => {
    renderPanel([LEARNED, ARCHIVED, PROPOSAL], false);
    fireEvent.click(screen.getByRole("button", { name: /Archiviert/ }));
    for (const name of ["Bearbeiten", "Löschen", "Wiederherstellen", "Übernehmen", "Verwerfen"]) {
      expect(screen.queryByRole("button", { name }), name).toBeNull();
    }
    expect(screen.getByText(LEARNED.content)).toBeInTheDocument();
  });

  it("shows the empty state", () => {
    renderPanel([]);
    expect(screen.getByText("Leer")).toBeInTheDocument();
  });
});

describe("AgentLearningSwitch", () => {
  it("has the exact label and help, and switches learning off", async () => {
    api.put.mockResolvedValue({ id: "a1", learnFromOutcomes: false });
    render(<AgentLearningSwitch agent={{ id: "a1", learnFromOutcomes: true }} mayManage />, {
      wrapper,
    });
    const toggle = screen.getByRole("switch", { name: "Aus Ergebnissen lernen" });
    expect(toggle).toBeChecked();
    expect(screen.getByText(HELP)).toBeInTheDocument();
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith("/agents/a1/learning", { enabled: false }),
    );
  });

  it("reads on for an agent from an older server", () => {
    render(<AgentLearningSwitch agent={{ id: "a1" }} mayManage />, { wrapper });
    expect(screen.getByRole("switch", { name: "Aus Ergebnissen lernen" })).toBeChecked();
  });

  it("is read-only without write rights", () => {
    render(
      <AgentLearningSwitch agent={{ id: "a1", learnFromOutcomes: true }} mayManage={false} />,
      {
        wrapper,
      },
    );
    expect(screen.getByRole("switch", { name: "Aus Ergebnissen lernen" })).toBeDisabled();
  });
});

describe("LearningSetting (organisation)", () => {
  it("reads and switches the organisation's learning", async () => {
    api.get.mockResolvedValue({ enabled: true });
    api.put.mockResolvedValue({ enabled: false });
    render(<LearningSetting />, { wrapper });
    const toggle = await screen.findByRole("switch", { name: "Aus Ergebnissen lernen" });
    await waitFor(() => expect(toggle).toBeChecked());
    expect(api.get).toHaveBeenCalledWith("/settings/learning");
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith("/settings/learning", { enabled: false }),
    );
  });

  it("is read-only without settings:manage", async () => {
    may.settingsManage = false;
    api.get.mockResolvedValue({ enabled: true });
    render(<LearningSetting />, { wrapper });
    const toggle = await screen.findByRole("switch", { name: "Aus Ergebnissen lernen" });
    await waitFor(() => expect(toggle).toBeChecked());
    expect(toggle).toBeDisabled();
  });
});

describe("a note for a local model only", () => {
  it("says so at an agent's note, and at no other", () => {
    renderPanel([NOTED, { ...LEARNED, localModelOnly: true }]);
    const line = screen.getByText(/^Wird nur mit einem lokalen Modell genutzt/);
    expect(line.closest("li")).toHaveTextContent(LEARNED.content);
  });
});

describe("a note from a blocked system", () => {
  it("says why its text is hidden, and leaves only throwing it away", () => {
    const kept = {
      title: "",
      content: "",
      createdAt: "2026-12-10T10:00:00Z",
      hidden: "blocked",
      kind: "always" as const,
      onlyWhenNeeded: true,
      localModelOnly: true,
    };
    const spies = { edit: vi.fn(), del: vi.fn(), reject: vi.fn() };
    render(
      <MemoryPanel
        bare
        records={[
          { ...kept, id: "live" },
          { ...kept, id: "present", onlyWhenNeeded: false },
          { ...kept, id: "proposed", status: "pending" },
          { ...kept, id: "old", archived: true },
        ]}
        isLoading={false}
        mayManage
        onDelete={spies.del}
        renderEditor={spies.edit}
        onRestore={vi.fn()}
        onAccept={vi.fn()}
        onReject={spies.reject}
        busyId={null}
        emptyLabel=""
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /Archiviert/ }));
    expect(screen.getAllByText(/^Ausgeblendet: .* gesperrt/)).toHaveLength(4);
    // Oscar reads it neither always nor when it is needed.
    expect(screen.queryByText(/Immer dabei|gebraucht wird|lokalen Modell/)).toBeNull();
    for (const name of ["Bearbeiten", "Übernehmen", "Wiederherstellen"]) {
      expect(screen.queryByRole("button", { name })).toBeNull();
    }
    screen.getAllByRole("button", { name: "Löschen" }).forEach((b) => fireEvent.click(b));
    expect(spies.del.mock.calls).toEqual([["live"], ["present"], ["old"]]);
    fireEvent.click(screen.getByRole("button", { name: "Verwerfen" }));
    expect(spies.reject).toHaveBeenCalledWith("proposed");
  });
});

// The onboarding's guardrails step: the just-connected tool is switched on
// for the department (assignment only -- a shared frame takes no limits),
// and the agent just hired gets its basic setting ("Was darf er?" tiles),
// published with the hire.
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { GuardrailsStep } from "@/components/onboarding/guardrails-step";
import { LanguageProvider } from "@/lib/i18n";
import { MAIL_WITH_CALENDAR } from "@/test/guardrail-fixtures";

const { toastSuccess } = vi.hoisted(() => ({ toastSuccess: vi.fn() }));
vi.mock("sonner", () => ({ toast: { success: toastSuccess, error: vi.fn() } }));

const { getTools, putTools, getConnections, getRules, putRules, post } = vi.hoisted(() => ({
  getTools: vi.fn(),
  putTools: vi.fn(),
  getConnections: vi.fn(),
  getRules: vi.fn(),
  putRules: vi.fn(),
  post: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: {
      get: (path: string) =>
        path.endsWith("/tools")
          ? getTools()
          : path.endsWith("/guardrails")
            ? getRules(path)
            : getConnections(),
      put: (path: string, body: unknown) =>
        path.endsWith("/guardrails") ? putRules(path, body) : putTools(path, body),
      post,
    },
  };
});

const AGENT_RULES = {
  basic: "ausgewogen",
  rules: [
    {
      id: "dept-off",
      scope: { connection: "Mail" },
      state: "never",
      conditions: [],
      accepted: true,
      origin: "migrated",
      status: { check: "checkable", detail: {} },
    },
  ],
  actions: [],
  adminRows: [],
  mayEdit: true,
  internalDomains: [],
};

function renderWithClient(ui: React.ReactElement) {
  // `retry: false` -- a rejected `getTools()` must flip `isError` at once.
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("GuardrailsStep", () => {
  beforeEach(() => {
    getTools.mockReset();
    putTools.mockReset();
    getConnections.mockReset();
    getRules.mockReset();
    putRules.mockReset();
    post.mockReset();
    toastSuccess.mockReset();
    getTools.mockResolvedValue({ tools: {} });
    getConnections.mockResolvedValue([{ id: "new-connection-id", name: "Odoo CRM" }]);
    putTools.mockResolvedValue({ tools: {} });
    getRules.mockResolvedValue(AGENT_RULES);
    putRules.mockResolvedValue(AGENT_RULES);
    post.mockResolvedValue({});
  });

  it("merges into the existing frame, keeping the other tools' entries as stored", async () => {
    const existing = {
      enabled: true,
      read: true,
      modify: false,
      approval_eur: 100,
      default_connection_id: null,
    };
    getTools.mockResolvedValue({
      tools: {
        "existing-connection-id": existing,
        // As an old template stored it: words the write side refuses.
        crm: { enabled: true, read: true, write: true, send: true },
      },
    });
    const onDone = vi.fn();
    renderWithClient(
      <GuardrailsStep departmentId="dept-1" connectionId="new-connection-id" onDone={onDone} />,
    );

    fireEvent.click(await screen.findByRole("button", { name: /continue/i }));

    await waitFor(() => expect(putTools).toHaveBeenCalled());
    const [, body] = putTools.mock.calls[0];
    // The other tool stays exactly as stored: its old limits survive.
    expect(body.tools["existing-connection-id"]).toEqual(existing);
    expect(body.tools.crm).toEqual({ enabled: true, read: true });
    // Keyed by the connection's name, the key the runtime reads.
    expect(body.tools["Odoo CRM"]).toEqual({ enabled: true, read: true, modify: true });
    expect(body.tools).not.toHaveProperty("new-connection-id");
    await waitFor(() => expect(onDone).toHaveBeenCalled());
  });

  it("switches an already-named connection on without touching its limits", async () => {
    const stored = { enabled: false, read: true, modify: false };
    getTools.mockResolvedValue({ tools: { "Odoo CRM": stored } });
    renderWithClient(
      <GuardrailsStep departmentId="dept-1" connectionId="new-connection-id" onDone={vi.fn()} />,
    );
    fireEvent.click(await screen.findByRole("button", { name: /continue/i }));
    await waitFor(() => expect(putTools).toHaveBeenCalled());
    expect(putTools.mock.calls[0][1].tools["Odoo CRM"]).toEqual({ ...stored, enabled: true });
  });

  it("names the connection in German too", async () => {
    window.localStorage.setItem("oc8-lang", "de");
    try {
      renderWithClient(
        <LanguageProvider>
          <GuardrailsStep
            departmentId="dept-1"
            connectionId="new-connection-id"
            agent={{ id: "a1", currentVersionNo: 1 }}
            onDone={vi.fn()}
          />
        </LanguageProvider>,
      );
      expect(
        await screen.findByText(/Wie weit darf dein Agent mit Odoo CRM selbstständig gehen/),
      ).toBeInTheDocument();
    } finally {
      window.localStorage.removeItem("oc8-lang");
    }
  });

  it("offers the basic setting tiles, Ausgewogen first", async () => {
    renderWithClient(
      <GuardrailsStep
        departmentId="dept-1"
        connectionId="new-connection-id"
        agent={{ id: "a1", currentVersionNo: 1 }}
        onDone={vi.fn()}
      />,
    );
    expect(await screen.findByRole("radio", { name: /Balanced/ })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByRole("radio", { name: /Careful/ })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: /Independent/ })).toBeInTheDocument();
  });

  it("saves the picked basic setting on the agent's rules and publishes it", async () => {
    const onDone = vi.fn();
    renderWithClient(
      <GuardrailsStep
        departmentId="dept-1"
        connectionId="new-connection-id"
        agent={{ id: "a1", currentVersionNo: 1 }}
        onDone={onDone}
      />,
    );
    fireEvent.click(await screen.findByRole("radio", { name: /Careful/ }));
    fireEvent.click(screen.getByRole("button", { name: /continue/i }));

    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(putRules).toHaveBeenCalledWith("/agents/a1/guardrails", {
      schemaVersion: 1,
      ownActions: [],
      basic: "vorsichtig",
      rules: [
        {
          id: "dept-off",
          scope: { connection: "Mail" },
          state: "never",
          conditions: [],
          accepted: true,
          origin: "migrated",
        },
      ],
    });
    expect(post).toHaveBeenCalledWith(
      "/agents/a1/versions",
      expect.objectContaining({ expectedCurrentVersionNo: 1 }),
    );
    // The tool is switched on first, so the rules see it.
    expect(putTools.mock.invocationCallOrder[0]).toBeLessThan(putRules.mock.invocationCallOrder[0]);
  });

  it("keeps the agent's own actions when it saves the basic setting", async () => {
    const own = {
      id: "oa_1",
      label: "Angebote bestätigen",
      connection: "Mail",
      tool: "mail_send",
      match: { to: "chef@firma.de" },
    };
    getRules.mockResolvedValue({ ...AGENT_RULES, ownActions: [own] });
    const onDone = vi.fn();
    renderWithClient(
      <GuardrailsStep
        departmentId="dept-1"
        connectionId="new-connection-id"
        agent={{ id: "a1", currentVersionNo: 1 }}
        onDone={onDone}
      />,
    );
    fireEvent.click(await screen.findByRole("radio", { name: /Careful/ }));
    fireEvent.click(screen.getByRole("button", { name: /continue/i }));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(putRules.mock.calls[0][1].ownActions).toEqual([own]);
  });

  it("Selbstständig adds the connections' suggested rules, unaccepted, and points to Was darf er?", async () => {
    getRules.mockResolvedValue({ ...AGENT_RULES, actions: [MAIL_WITH_CALENDAR] });
    const onDone = vi.fn();
    renderWithClient(
      <GuardrailsStep
        departmentId="dept-1"
        connectionId="new-connection-id"
        agent={{ id: "a1", currentVersionNo: 1 }}
        onDone={onDone}
      />,
    );
    fireEvent.click(await screen.findByRole("radio", { name: /Independent/ }));
    fireEvent.click(screen.getByRole("button", { name: /continue/i }));

    await waitFor(() => expect(onDone).toHaveBeenCalled());
    const [, body] = putRules.mock.calls[0];
    expect(body.basic).toBe("selbststaendig");
    expect(body.rules[0].id).toBe("dept-off");
    // Only the suggested tools the catalog lists; calendar_list_events is not.
    const added = body.rules.slice(1);
    expect(added.map((r: { scope: { tool: string } }) => r.scope.tool)).toEqual([
      "calendar_get_event",
      "contacts_get",
    ]);
    for (const r of added) {
      expect(r).toMatchObject({
        scope: { connection: MAIL_WITH_CALENDAR.connection },
        state: "never",
        accepted: false,
        origin: "user",
        text: "So it never tells strangers about appointments or contacts",
      });
    }
    expect(toastSuccess).toHaveBeenCalledWith(
      "Saved",
      expect.objectContaining({ description: expect.stringMatching(/Was darf er\?/) }),
    );
  });

  it("Ausgewogen adds no suggested rules and no review line", async () => {
    getRules.mockResolvedValue({ ...AGENT_RULES, actions: [MAIL_WITH_CALENDAR] });
    const onDone = vi.fn();
    renderWithClient(
      <GuardrailsStep
        departmentId="dept-1"
        connectionId="new-connection-id"
        agent={{ id: "a1", currentVersionNo: 1 }}
        onDone={onDone}
      />,
    );
    fireEvent.click(await screen.findByRole("button", { name: /continue/i }));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(putRules.mock.calls[0][1].rules).toHaveLength(1);
    expect(toastSuccess).toHaveBeenCalledWith("Saved", undefined);
  });

  it("without an agent, switches the tool on and leaves the rules alone", async () => {
    const onDone = vi.fn();
    renderWithClient(
      <GuardrailsStep departmentId="dept-1" connectionId="new-connection-id" onDone={onDone} />,
    );
    fireEvent.click(await screen.findByRole("button", { name: /continue/i }));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(putTools).toHaveBeenCalled();
    expect(putRules).not.toHaveBeenCalled();
    expect(screen.queryByRole("radio")).toBeNull();
  });

  it("never exposes a clickable Continue button when the connection cannot be resolved from the connections list", async () => {
    // `connectionId` must resolve to a real connection so the frame write is
    // keyed by its `name`; writing the id (the original bug) or an empty key
    // would both be worse than refusing to save.
    getConnections.mockResolvedValue([{ id: "some-other-connection-id", name: "Odoo CRM" }]);
    const onDone = vi.fn();
    renderWithClient(
      <GuardrailsStep departmentId="dept-1" connectionId="unresolvable-id" onDone={onDone} />,
    );
    await screen.findByText(/could not resolve this connection/i);
    expect(screen.queryByRole("button", { name: /continue|save/i })).not.toBeInTheDocument();
    expect(putTools).not.toHaveBeenCalled();
    expect(onDone).not.toHaveBeenCalled();
  });

  it("never exposes a clickable Continue button when the existing-tools fetch fails", async () => {
    // A save without the existing tools would PUT only the new one and wipe
    // every other tool already granted to this department.
    getTools.mockRejectedValue(new Error("network down"));
    const onDone = vi.fn();
    renderWithClient(
      <GuardrailsStep departmentId="dept-1" connectionId="new-connection-id" onDone={onDone} />,
    );
    await screen.findByText(/could not load/i);
    expect(screen.getByText("network down")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /continue|save/i })).not.toBeInTheDocument();
    expect(putTools).not.toHaveBeenCalled();
    expect(onDone).not.toHaveBeenCalled();
  });
});

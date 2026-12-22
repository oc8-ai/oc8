// A department's tools tab. A shared department's frame is dormant for
// guardrails (the backend refuses them, `guardrails_live_on_agents`): it
// switches connections on and off and names their default login, and says
// where an agent's limits are set. A personal department's closed frame is
// the admin's limit and keeps its editor.
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const setToolsMutate = vi.fn();
const setLimitsMutate = vi.fn();
const limits = vi.hoisted(() => ({
  data: { recordsPerRun: null as number | null, defaultRecordsPerRun: 5 },
}));
const GITHUB = vi.hoisted(() => ({
  enabled: true,
  read: true,
  modify: false,
  approval_eur: 50,
  approval_actions: ["merge_pr"],
  only: [],
  conditions: [],
  limits: [],
  default_connection_id: null as string | null,
}));
const LOGIN_ID = "6f1c0a52-3c3e-4e0b-9a55-2f6f9b3f9a10";
vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useDepartmentTools: () => ({
      data: {
        tools: {
          // A shared frame from before the rules: its limits are dormant.
          github: GITHUB,
          odoo: { enabled: false, read: true, modify: true },
          // As an old template stored it: words the write side refuses.
          crm: { enabled: true, read: true, write: true, send: true },
        },
        deviationCounts: { github: 3 },
        agentCount: 12,
      },
      isLoading: false,
      isError: false,
    }),
    useSetDepartmentTools: () => ({ mutate: setToolsMutate, isPending: false }),
    useDepartmentLimits: () => ({ data: limits.data, isError: false }),
    useSetDepartmentLimits: () => ({ mutate: setLimitsMutate, isPending: false }),
    useMcpLogins: () => ({
      data: [
        {
          id: LOGIN_ID,
          name: "github",
          credentialId: "cred-1",
          departmentId: null,
          connected: true,
          scopes: [],
          health: {},
        },
      ],
    }),
    useCredentials: () => ({ data: [{ id: "cred-1", name: "Team GitHub" }] }),
    useMcpConnections: () => ({
      data: ["github", "odoo"].map((name) => ({
        id: `c-${name}`,
        name,
        transport: "stdio",
        serverUrl: "",
        command: "",
        args: [],
        departmentId: null,
        connected: true,
        scopes: [],
        health: {},
        guardrailPresets: [],
        guardrailLibrary: null,
        hasValueSpec: false,
        pluginName: null,
        credentialType: null,
      })),
    }),
  };
});

import { DepartmentGuardrailsPanel } from "@/routes/departments.$id";

function renderPanel(personal = false) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <DepartmentGuardrailsPanel departmentId="dept-1" personal={personal} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  setToolsMutate.mockReset();
  setLimitsMutate.mockReset();
  limits.data = { recordsPerRun: null, defaultRecordsPerRun: 5 };
});

describe("DepartmentGuardrailsPanel on a shared department", () => {
  it("has no guardrail editor and says where an agent's limits are set", () => {
    renderPanel();
    expect(screen.getByText("What an agent may do is set on the agent.")).toBeInTheDocument();
    expect(screen.queryByText("Approval needed for")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Edit$/ })).toBeNull();
  });

  it("switches a connection off and keeps its dormant limits", async () => {
    renderPanel();
    fireEvent.click(screen.getByRole("switch", { name: "github" }));
    await waitFor(() => expect(setToolsMutate).toHaveBeenCalled());
    expect(setToolsMutate.mock.calls[0][0]).toEqual({
      github: { ...GITHUB, enabled: false },
      odoo: { enabled: false, read: true, modify: true },
      // Only the keys `PUT /departments/{id}/tools` takes (no write/send).
      crm: { enabled: true, read: true },
    });
  });

  it("removes the old limits only through the explicit action, after a warning", async () => {
    renderPanel();
    expect(screen.getByText(/github, crm still carry old limits/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Remove old limits" }));
    expect(setToolsMutate).not.toHaveBeenCalled();
    expect(
      screen.getByText(/New agents, including ones hired from templates, will no longer get/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Yes, remove them" }));
    await waitFor(() => expect(setToolsMutate).toHaveBeenCalled());
    expect(setToolsMutate.mock.calls[0][0]).toEqual({
      github: { enabled: true, read: true, modify: true, default_connection_id: null },
      odoo: { enabled: false, read: true, modify: true, default_connection_id: null },
      crm: { enabled: true, read: true, modify: true, default_connection_id: null },
    });
  });

  it("switches a connection on", async () => {
    renderPanel();
    fireEvent.click(screen.getByRole("switch", { name: "odoo" }));
    await waitFor(() => expect(setToolsMutate).toHaveBeenCalled());
    expect(setToolsMutate.mock.calls[0][0].crm).toEqual({ enabled: true, read: true });
    expect(setToolsMutate.mock.calls[0][0].odoo).toEqual({
      enabled: true,
      read: true,
      modify: true,
    });
  });

  it("sets the default login of a connection", async () => {
    renderPanel();
    fireEvent.change(screen.getByRole("combobox", { name: "Default login for github" }), {
      target: { value: LOGIN_ID },
    });
    await waitFor(() => expect(setToolsMutate).toHaveBeenCalled());
    expect(setToolsMutate.mock.calls[0][0].github).toEqual({
      ...GITHUB,
      default_connection_id: LOGIN_ID,
    });
    expect(screen.getByRole("option", { name: "Team GitHub" })).toBeInTheDocument();
  });
});

describe("DepartmentGuardrailsPanel on a personal department", () => {
  it("keeps the admin's frame editor with its deviation count", () => {
    renderPanel(true);
    expect(screen.getByText(/3.*12|3 von 12|3 of 12/i)).toBeInTheDocument();
  });
});

describe.each([false, true])("Records one run may change (personal: %s)", (personal) => {
  const field = () => screen.getByRole("textbox", { name: "Records one run may change" });
  const noLimit = () => screen.getByRole("checkbox", { name: "No limit" });
  const save = () => screen.getByRole("button", { name: "Save" });

  it("saves a whole number", () => {
    renderPanel(personal);
    expect(field()).toHaveValue("");
    expect(field()).toHaveAttribute("placeholder", "5");
    expect(save()).toBeDisabled();
    fireEvent.change(field(), { target: { value: "20" } });
    fireEvent.click(save());
    expect(setLimitsMutate.mock.calls[0][0]).toBe(20);
  });

  it("saves an empty field as the default, never as no limit", () => {
    limits.data = { recordsPerRun: 20, defaultRecordsPerRun: 5 };
    renderPanel(personal);
    expect(field()).toHaveValue("20");
    fireEvent.change(field(), { target: { value: " " } });
    fireEvent.click(save());
    expect(setLimitsMutate.mock.calls[0][0]).toBeNull();
  });

  it("lifts the limit through the checkbox only", () => {
    renderPanel(personal);
    fireEvent.click(noLimit());
    expect(field()).toBeDisabled();
    fireEvent.click(save());
    expect(setLimitsMutate.mock.calls[0][0]).toBe(0);
  });

  it("shows a lifted limit and can set one again", () => {
    limits.data = { recordsPerRun: 0, defaultRecordsPerRun: 5 };
    renderPanel(personal);
    expect(noLimit()).toBeChecked();
    fireEvent.click(noLimit());
    expect(field()).toHaveValue("");
    fireEvent.click(save());
    expect(setLimitsMutate.mock.calls[0][0]).toBeNull();
  });

  it.each(["0", "-1", "2.5", "1e3", "ten"])("refuses %s", (text) => {
    renderPanel(personal);
    fireEvent.change(field(), { target: { value: text } });
    expect(save()).toBeDisabled();
    expect(screen.getByRole("alert")).toHaveTextContent("Enter a whole number from 1.");
  });
});

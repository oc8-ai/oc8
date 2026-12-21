// A login connected from the hire wizard's dropdown comes back chosen: the
// nested connect dialog hands the new login to the dropdown.
import "./setup";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { state, setDepartments } = vi.hoisted(() => ({
  state: {
    mine: [] as unknown[],
    org: [] as unknown[],
    may: new Set<string>(["integration:manage", "secret:view", "secret:manage"]),
    created: null as null | Record<string, unknown>,
  },
  setDepartments: vi.fn(),
}));

vi.mock("@/lib/governance-hooks", () => ({ useMay: () => (p: string) => state.may.has(p) }));
vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return {
    ...actual,
    useMyConnections: () => ({ data: state.mine }),
    useSetCredentialDepartments: () => ({ mutateAsync: setDepartments }),
  };
});
vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return { ...actual, useCredentials: () => ({ data: state.org }) };
});
// The dialog itself is tested elsewhere: here it connects at once.
vi.mock("@/components/connections/connect-dialog", () => ({
  ConnectDialog: ({
    open,
    defaultOwner,
    onConnected,
  }: {
    open: boolean;
    defaultOwner?: string;
    onConnected?: (c: unknown) => void;
  }) =>
    open ? (
      <button
        type="button"
        onClick={() => onConnected?.({ owner: defaultOwner, ...state.created })}
      >
        finish-connect
      </button>
    ) : null,
}));

import { LoginSelect } from "@/components/login-select";

const ODOO = {
  integration: "odoo_mcp",
  kind: "credential",
  credentialType: "odoo_login",
  provider: null,
};

function renderSelect(
  props: { organisationOnly?: boolean; personal?: boolean; agentId?: string } = {},
) {
  const onChange = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Harness() {
    const [value, setValue] = useState("");
    return (
      <LoginSelect
        service={ODOO}
        departmentId="d1"
        personal={props.personal ?? false}
        organisationOnly={props.organisationOnly}
        agentId={props.agentId}
        value={value}
        onChange={(id, owner) => {
          setValue(id);
          onChange(id, owner);
        }}
        ariaLabel="Login for Odoo"
      />
    );
  }
  render(
    <QueryClientProvider client={client}>
      <Harness />
    </QueryClientProvider>,
  );
  return onChange;
}

function chooseNew() {
  const trigger = screen.getByRole("combobox", { name: /Login for Odoo/ });
  trigger.focus();
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
  fireEvent.click(screen.getByRole("option", { name: /Connect a new one/ }));
}

beforeEach(() => {
  state.mine = [];
  state.org = [];
  state.may = new Set(["integration:manage", "secret:view", "secret:manage"]);
  state.created = null;
  setDepartments.mockReset();
  setDepartments.mockResolvedValue({});
});

describe("LoginSelect connecting a new login", () => {
  it("connecting a new login from LoginSelect selects it", async () => {
    state.created = {
      id: "c1",
      owner: "me",
      accountLabel: "Odoo",
      kind: "credential",
      credentialType: "odoo_login",
      status: "ok",
    };
    const onChange = renderSelect();
    chooseNew();
    fireEvent.click(screen.getByRole("button", { name: "finish-connect" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith("c1", "me"));
    expect(screen.getByRole("combobox", { name: /Login for Odoo/ })).toHaveTextContent("Odoo");
    expect(setDepartments).not.toHaveBeenCalled();
  });

  it("an organisation login just created for a department template is offered", async () => {
    state.created = {
      id: "o9",
      owner: "organisation",
      accountLabel: "Odoo company",
      kind: "credential",
      credentialType: "odoo_login",
      status: "ok",
    };
    const onChange = renderSelect({ organisationOnly: true, personal: true });
    chooseNew();
    fireEvent.click(screen.getByRole("button", { name: "finish-connect" }));
    // Enabled for the department it is hired into, so the hire may use it.
    await waitFor(() =>
      expect(setDepartments).toHaveBeenCalledWith({
        id: "o9",
        departmentIds: ["d1"],
        allDepartments: false,
      }),
    );
    expect(onChange).toHaveBeenCalledWith("o9", "organisation");
    expect(screen.getByRole("combobox", { name: /Login for Odoo/ })).toHaveTextContent(
      "Odoo company",
    );
  });

  it("keeps a new login whose first test failed, saying so", async () => {
    state.created = {
      id: "c2",
      owner: "me",
      accountLabel: "Odoo mine",
      kind: "credential",
      credentialType: "odoo_login",
      status: "failed",
    };
    // The list (refetched) holds it as failed: not offered as a choice.
    state.mine = [{ ...state.created }];
    const onChange = renderSelect();
    chooseNew();
    fireEvent.click(screen.getByRole("button", { name: "finish-connect" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith("c2", "me"));
    expect(screen.getByRole("combobox", { name: /Login for Odoo/ })).toHaveTextContent("Odoo mine");
    expect(screen.getByText(/test of this login failed/i)).toBeInTheDocument();
  });

  it("does not offer a new organisation login to who may not connect one, and says why", () => {
    state.may = new Set(["secret:view"]);
    renderSelect({ organisationOnly: true, personal: true });
    const trigger = screen.getByRole("combobox", { name: /Login for Odoo/ });
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    expect(screen.queryByRole("option", { name: /Connect a new one/ })).toBeNull();
    expect(screen.getByText(/Only an administrator can connect/)).toBeInTheDocument();
  });
});

describe("LoginSelect and another agent's own login", () => {
  const agentOnly = {
    id: "agent-1-odoo",
    name: "Odoo (Agent 1)",
    credentialType: "odoo_login",
    departmentIds: [],
    allDepartments: false,
    agentIds: ["agent-1"],
  };
  const orgWide = {
    id: "org-odoo",
    name: "Odoo (Organisation)",
    credentialType: "odoo_login",
    departmentIds: [],
    allDepartments: true,
    agentIds: [],
  };

  function options() {
    const trigger = screen.getByRole("combobox", { name: /Login for Odoo/ });
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    return screen.getAllByRole("option").map((o) => o.textContent ?? "");
  }

  it("is not offered to an administrator choosing for a new or other agent", () => {
    state.org = [agentOnly, orgWide];
    renderSelect();
    const offered = options();
    expect(offered.some((o) => o.includes("Odoo (Organisation)"))).toBe(true);
    expect(offered.some((o) => o.includes("Odoo (Agent 1)"))).toBe(false);
  });

  it("is offered for the agent it was connected for", () => {
    state.org = [agentOnly];
    state.may = new Set(["secret:view"]); // no administrator: enabled logins only
    renderSelect({ agentId: "agent-1" });
    expect(options().some((o) => o.includes("Odoo (Agent 1)"))).toBe(true);
  });
});

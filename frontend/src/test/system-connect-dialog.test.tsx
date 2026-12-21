import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { checkSystem, connectSystem } = vi.hoisted(() => ({
  checkSystem: vi.fn(),
  connectSystem: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    fetchSystemIcon: () => Promise.resolve(null),
    api: {
      get: () => Promise.resolve([]),
      post: (path: string, body?: unknown) => {
        if (path === "/systems/check") return checkSystem(body);
        if (path === "/systems/connect") return connectSystem(body);
        return Promise.resolve({});
      },
    },
  };
});

import { ApiError } from "@/lib/api";
import type { SystemEntry, SystemScope, ScopeRefusal } from "@/lib/systems";
import { SystemConnectDialog } from "@/components/systems/system-connect-dialog";

function odoo(scopes: Partial<Record<SystemScope, ScopeRefusal | null>> = {}): SystemEntry {
  return {
    name: "odoo_mcp",
    label: "Odoo",
    summary: "ERP",
    summaryTranslations: {},
    category: "erp",
    kind: "credential",
    toolKey: "odoo",
    credentialType: "odoo_login",
    credentialFields: [
      { key: "url", label: "Server URL", kind: "url", required: true },
      { key: "database", label: "Database", kind: "text", required: true },
      { key: "username", label: "Username", kind: "text", required: true },
      { key: "password", label: "API key", kind: "password", required: true },
    ],
    installed: false,
    enabled: false,
    capaId: null,
    connectVia: "window",
    scopes: { agent: null, department: null, org: null, ...scopes },
    connectedScope: null,
    connectedCredentialId: null,
  };
}

type Props = Partial<React.ComponentProps<typeof SystemConnectDialog>>;

function renderDialog(props: Props = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onOpenChange = vi.fn();
  render(
    <QueryClientProvider client={qc}>
      <SystemConnectDialog
        open
        onOpenChange={onOpenChange}
        system={odoo()}
        context={{ agentId: "agent-1" }}
        defaultScope="agent"
        {...props}
      />
    </QueryClientProvider>,
  );
  return { onOpenChange };
}

function fill() {
  const set = (label: string, value: string) =>
    fireEvent.change(screen.getByLabelText(label, { exact: false }), { target: { value } });
  set("Server URL", "https://odoo.acme.test");
  set("Database", "acme");
  set("Username", "anna@acme.test");
  set("API key", "s3cret");
}

const connectButton = () => screen.getByRole("button", { name: "Connect" });
const testButton = () => screen.getByRole("button", { name: "Test connection" });

async function passTest() {
  checkSystem.mockResolvedValueOnce({ ok: true, reason: null, detail: null, label: "anna" });
  fireEvent.click(testButton());
  await screen.findByText("Connected as anna");
}

describe("SystemConnectDialog", () => {
  beforeEach(() => {
    checkSystem.mockReset();
    connectSystem.mockReset();
  });

  it("keeps Connect disabled until a test of the current values passed", async () => {
    renderDialog();
    expect(screen.getByRole("heading", { name: "Connect Odoo" })).toBeInTheDocument();
    fill();
    expect(connectButton()).toBeDisabled();
    await passTest();
    expect(checkSystem).toHaveBeenCalledWith({
      capa: "odoo_mcp",
      fieldValues: {
        url: "https://odoo.acme.test",
        database: "acme",
        username: "anna@acme.test",
        password: "s3cret",
      },
    });
    expect(connectButton()).toBeEnabled();
  });

  it("shows the host while testing", async () => {
    renderDialog();
    fill();
    checkSystem.mockReturnValueOnce(new Promise(() => {}));
    fireEvent.click(testButton());
    expect(
      await screen.findByText("Checking the connection to odoo.acme.test …"),
    ).toBeInTheDocument();
    expect(connectButton()).toBeDisabled();
  });

  it("editing a field resets the test", async () => {
    renderDialog();
    fill();
    await passTest();
    fireEvent.change(screen.getByLabelText("API key", { exact: false }), {
      target: { value: "other" },
    });
    expect(screen.queryByText("Connected as anna")).not.toBeInTheDocument();
    expect(connectButton()).toBeDisabled();
  });

  it("says why a test failed", async () => {
    renderDialog();
    fill();
    checkSystem.mockResolvedValueOnce({ ok: false, reason: "auth", detail: "x", label: null });
    fireEvent.click(testButton());
    expect(await screen.findByText("The username or API key is not correct.")).toBeInTheDocument();
    expect(connectButton()).toBeDisabled();
  });

  it("shows no scope it may not use", () => {
    renderDialog({
      system: odoo({ department: "not_allowed", org: "not_allowed" }),
    });
    expect(screen.getAllByRole("radio")).toHaveLength(1);
    expect(screen.getByRole("radio", { name: "Only this agent" })).toBeChecked();
  });

  it("explains when no scope is left", async () => {
    renderDialog({
      system: odoo({ agent: "not_allowed", department: "not_allowed", org: "not_allowed" }),
    });
    expect(screen.queryAllByRole("radio")).toHaveLength(0);
    expect(
      screen.getByText("You may not connect this system here. Ask an administrator."),
    ).toBeInTheDocument();
    fill();
    await passTest();
    expect(connectButton()).toBeDisabled();
  });

  it("defaults to the preferred scope when allowed", () => {
    renderDialog({ defaultScope: "org" });
    expect(screen.getByRole("radio", { name: "The whole organisation" })).toBeChecked();
  });

  it("falls back to the first allowed scope", () => {
    renderDialog({ defaultScope: "org", system: odoo({ org: "org_has_login" }) });
    expect(screen.getByRole("radio", { name: "Only this agent" })).toBeChecked();
    expect(screen.queryByRole("radio", { name: "The whole organisation" })).toBeNull();
  });

  it("connects with the chosen scope and context", async () => {
    const onConnected = vi.fn();
    const result = {
      toolKey: "odoo",
      connectionId: "c1",
      credential: { id: "cred-1" },
      check: { ok: true, reason: null, detail: null, label: "anna" },
      installedNow: true,
      scope: "agent",
    };
    connectSystem.mockResolvedValueOnce(result);
    const { onOpenChange } = renderDialog({ onConnected });
    fill();
    await passTest();
    fireEvent.click(connectButton());
    await waitFor(() => expect(onConnected).toHaveBeenCalledWith(result));
    expect(connectSystem).toHaveBeenCalledWith({
      capa: "odoo_mcp",
      fieldValues: {
        url: "https://odoo.acme.test",
        database: "acme",
        username: "anna@acme.test",
        password: "s3cret",
      },
      scope: "agent",
      agentId: "agent-1",
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("shows the server's failed final test", async () => {
    connectSystem.mockRejectedValueOnce(
      new ApiError("x", 422, {
        detail: {
          code: "connection_test_failed",
          check: { ok: false, reason: "unreachable", detail: null, label: null },
        },
      }),
    );
    const onConnected = vi.fn();
    const { onOpenChange } = renderDialog({ onConnected });
    fill();
    await passTest();
    fireEvent.click(connectButton());
    expect(
      await screen.findByText("The server cannot be reached. Please check the address."),
    ).toBeInTheDocument();
    expect(onConnected).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(connectButton()).toBeDisabled();
  });

  it("explains a refused scope from the server", async () => {
    connectSystem.mockRejectedValueOnce(
      new ApiError("x", 403, { detail: { code: "scope_not_allowed", reason: "org_has_login" } }),
    );
    renderDialog({ defaultScope: "org" });
    fill();
    await passTest();
    fireEvent.click(connectButton());
    expect(
      await screen.findByText("The organisation already has a login for this system.", {
        exact: false,
      }),
    ).toBeInTheDocument();
  });

  it("hands checked values back in hire mode without saving", async () => {
    const onPending = vi.fn();
    const { onOpenChange } = renderDialog({ pending: true, onPending, context: {} });
    fill();
    await passTest();
    fireEvent.click(screen.getByRole("button", { name: "Use when hiring" }));
    expect(onPending).toHaveBeenCalledWith({
      capa: "odoo_mcp",
      fieldValues: {
        url: "https://odoo.acme.test",
        database: "acme",
        username: "anna@acme.test",
        password: "s3cret",
      },
      scope: "agent",
      label: "Odoo",
      toolKey: "odoo",
    });
    expect(connectSystem).not.toHaveBeenCalled();
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });
});

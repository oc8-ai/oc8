import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    fetchSystemIcon: () => Promise.resolve(null),
    api: {
      get: (path: string) => get(path),
      post: (path: string, body?: unknown) => post(path, body),
    },
  };
});

import { ConnectSystemButton } from "@/components/systems/connect-system-button";
import type { ScopeRefusal, SystemEntry, SystemScope } from "@/lib/systems";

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
      { key: "password", label: "API key", kind: "password", required: true },
    ],
    installed: true,
    enabled: true,
    capaId: "c-odoo",
    connectVia: "window",
    scopes: { agent: "no_department", department: null, org: null, ...scopes },
    connectedScope: null,
    connectedCredentialId: null,
  };
}

const DEPARTMENTS = [
  { id: "sales", name: "Sales", kind: "standard" },
  { id: "support", name: "Support", kind: "standard" },
  { id: "anna", name: "Anna", kind: "personal" },
];

/** The catalogue per context: none (the page), or one department. */
let catalogue: (departmentId: string | null) => SystemEntry[];

function serve(path: string) {
  if (path.startsWith("/departments"))
    return Promise.resolve({ items: DEPARTMENTS, totalCount: DEPARTMENTS.length });
  if (path.startsWith("/systems")) {
    const departmentId = new URLSearchParams(path.split("?")[1] ?? "").get("departmentId");
    return Promise.resolve(catalogue(departmentId));
  }
  return Promise.resolve([]);
}

function renderButton() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ConnectSystemButton />
    </QueryClientProvider>,
  );
}

async function openAndFill() {
  fireEvent.click(await screen.findByRole("button", { name: "Connect a system" }));
  fireEvent.click(await screen.findByRole("button", { name: /Odoo/ }));
  fireEvent.change(await screen.findByLabelText("Server URL", { exact: false }), {
    target: { value: "https://odoo.acme.test" },
  });
  fireEvent.change(screen.getByLabelText("API key", { exact: false }), {
    target: { value: "s3cret" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
  await screen.findByText("Connected as anna");
}

describe("System verbinden on Connections", () => {
  beforeEach(() => {
    get.mockReset().mockImplementation(serve);
    post.mockReset().mockImplementation((path: string, body: unknown) => {
      if (path === "/systems/check")
        return Promise.resolve({ ok: true, reason: null, detail: null, label: "anna" });
      if (path === "/systems/connect")
        return Promise.resolve({
          toolKey: "odoo",
          connectionId: "conn-1",
          credential: {},
          check: { ok: true, reason: null, detail: null, label: "anna" },
          installedNow: false,
          scope: (body as { scope: SystemScope }).scope,
        });
      return Promise.resolve({});
    });
    catalogue = (departmentId) =>
      departmentId === "support" ? [odoo({ department: "department_has_login" })] : [odoo()];
  });

  it("offers System verbinden to an administrator and starts with the gallery", async () => {
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Connect a system" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("button", { name: /Odoo/ })).toBeInTheDocument();
    expect(within(dialog).queryByLabelText("Server URL", { exact: false })).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: /Odoo/ }));
    expect(await screen.findByRole("heading", { name: "Connect Odoo" })).toBeInTheDocument();
    // No agent here: the organisation is the default, and "only this agent"
    // is not offered.
    expect(screen.getByRole("radio", { name: "The whole organisation" })).toBeChecked();
    expect(screen.queryByRole("radio", { name: "Only this agent" })).toBeNull();
  });

  it("connects org-wide without a department", async () => {
    renderButton();
    await openAndFill();
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/systems/connect", {
        capa: "odoo_mcp",
        fieldValues: { url: "https://odoo.acme.test", password: "s3cret" },
        scope: "org",
      }),
    );
  });

  it("hides System verbinden without a scope", async () => {
    catalogue = () => [
      odoo({ department: "not_allowed", org: "not_allowed" }),
      { ...odoo({ department: null, org: null }), name: "google", connectVia: "oauth" },
    ];
    renderButton();
    await waitFor(() => expect(get).toHaveBeenCalledWith("/systems"));
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByRole("button", { name: "Connect a system" })).toBeNull();
  });

  it("asks for a department when the department scope is chosen", async () => {
    renderButton();
    await openAndFill();
    fireEvent.click(screen.getByRole("radio", { name: "The department" }));
    const select = await screen.findByRole("combobox", { name: "Which department?" });
    // Only departments that may get this login: not Support (it has one),
    // not a personal department.
    await waitFor(() =>
      expect(
        within(select)
          .getAllByRole("option")
          .map((o) => o.textContent),
      ).toEqual(["Choose a department", "Sales"]),
    );
    expect(screen.getByRole("button", { name: "Connect" })).toBeDisabled();
    fireEvent.change(select, { target: { value: "sales" } });
    expect(screen.getByRole("button", { name: "Connect" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/systems/connect", {
        capa: "odoo_mcp",
        fieldValues: { url: "https://odoo.acme.test", password: "s3cret" },
        scope: "department",
        departmentId: "sales",
      }),
    );
  });
});

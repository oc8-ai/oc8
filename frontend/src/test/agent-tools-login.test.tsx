import "./setup";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentDetail } from "@/lib/hooks-agent-detail";
import { LanguageProvider } from "@/lib/i18n";

const state = vi.hoisted(() => ({
  setAccess: vi.fn(),
  resetAccess: vi.fn(),
  access: [] as unknown[],
  mine: [] as unknown[],
  org: [] as unknown[],
}));

vi.mock("@/lib/hooks-agent-detail", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks-agent-detail")>();
  return { ...actual, useUpdateNarrowing: () => ({ mutate: vi.fn(), isPending: false }) };
});
vi.mock("@/lib/governance-hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/governance-hooks")>();
  return { ...actual, useMay: () => () => true };
});
vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return {
    ...actual,
    useAgentToolAccess: () => ({ data: state.access }),
    useSetAgentToolAccess: () => ({ mutateAsync: state.setAccess }),
    useResetAgentToolAccess: () => ({ mutateAsync: state.resetAccess }),
    useMyConnections: () => ({ data: state.mine }),
    useIntegrations: () => ({
      data: [
        {
          name: "email",
          label: "Email",
          summary: "",
          toolKey: "email",
          kind: "credential",
          provider: null,
          credentialType: "mail_account",
          credentialFields: [],
          available: true,
          capaId: "c-mail",
        },
      ],
    }),
  };
});
vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useMcpConnections: () => ({ data: [] }),
    useMcpLogins: () => ({ data: [] }),
    useConnectionToolNames: () => ({ data: { names: [] } }),
    useCredentials: () => ({ data: state.org }),
    useMyPersonalDepartment: () => ({
      data: { enabled: true, department: { id: "dept-me", deletedAt: null } },
    }),
  };
});

import { AgentConnectionsPanel } from "@/routes/agents.$id";

const TOOL = {
  enabled: true,
  read: true,
  modify: true,
  approvalEur: null,
  approvalActions: [],
  only: null,
};
const AGENT: Partial<AgentDetail> = {
  id: "agent-1",
  name: "Mail assistant",
  departmentId: "dept-me",
  departmentFrameTools: { email: TOOL },
  effectiveTools: { email: TOOL },
  narrowingTools: {},
};

const own = (id: string, label: string) => ({
  id,
  kind: "credential",
  integration: "email",
  provider: null,
  credentialType: "mail_account",
  accountLabel: label,
  owner: "me",
  status: "ok",
  incomplete: [],
});
const fixedTo = (credentialId: string, over: Record<string, unknown> = {}) => ({
  toolKey: "email",
  integration: "email",
  label: "Email",
  kind: "credential",
  mode: "fixed",
  defaultMode: "organisation",
  oauthConnectionId: null,
  credentialId,
  targetLabel: "GMX",
  targetOwnerName: null,
  targetMissing: false,
  needsConfirmation: false,
  confirmationReason: null,
  ...over,
});

function renderPanel() {
  window.localStorage.setItem("oc8-lang", "de");
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <LanguageProvider>
        <AgentConnectionsPanel agent={AGENT as AgentDetail} mayManage />
      </LanguageProvider>
    </QueryClientProvider>,
  );
}

function openSelect() {
  const trigger = screen.getByRole("combobox", { name: "Zugang für Email" });
  trigger.focus();
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
}

describe("the Tools tab's login of an app", () => {
  beforeEach(() => {
    state.setAccess.mockReset().mockResolvedValue({});
    state.resetAccess.mockReset().mockResolvedValue({});
    state.mine = [own("cred-gmx", "GMX"), own("cred-work", "Work mail")];
    state.org = [];
    state.access = [];
  });

  it("shows the person's own login the agent is bound to", () => {
    state.access = [fixedTo("cred-gmx")];
    renderPanel();
    const trigger = screen.getByRole("combobox", { name: "Zugang für Email" });
    expect(trigger).toHaveTextContent("GMX");
    expect(trigger).toHaveTextContent("Meins");
  });

  it("binds another own login, confirming the share", async () => {
    state.access = [fixedTo("cred-gmx")];
    renderPanel();
    openSelect();
    fireEvent.click(await screen.findByRole("option", { name: /Work mail/ }));
    await waitFor(() =>
      expect(state.setAccess).toHaveBeenCalledWith({
        toolKey: "email",
        body: { mode: "fixed", credentialId: "cred-work", confirmShare: true },
      }),
    );
  });

  it("binds an organisation login enabled for the department, without a share", async () => {
    state.mine = [];
    state.org = [
      {
        id: "org-1",
        name: "Shared inbox",
        credentialType: "mail_account",
        departmentIds: ["dept-me"],
      },
    ];
    renderPanel();
    openSelect();
    fireEvent.click(await screen.findByRole("option", { name: /Shared inbox/ }));
    await waitFor(() =>
      expect(state.setAccess).toHaveBeenCalledWith({
        toolKey: "email",
        body: { mode: "fixed", credentialId: "org-1" },
      }),
    );
  });

  it("names another member's bound login and can drop the fixed login", async () => {
    state.mine = [];
    state.access = [fixedTo("cred-ben", { targetLabel: "ben@acme.de", targetOwnerName: "Ben" })];
    renderPanel();
    expect(screen.getByRole("combobox", { name: "Zugang für Email" })).toHaveTextContent(
      "ben@acme.de (Ben)",
    );
    openSelect();
    fireEvent.click(await screen.findByRole("option", { name: "Kein fester Zugang" }));
    await waitFor(() => expect(state.resetAccess).toHaveBeenCalledWith("email"));
  });
});

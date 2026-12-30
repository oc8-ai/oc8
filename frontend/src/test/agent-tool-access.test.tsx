import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentToolAccess } from "@/lib/connections";
import { LanguageProvider } from "@/lib/i18n";

const access = vi.fn();
const options = vi.fn();
const setAccess = vi.fn();
const reset = vi.fn();
const effective = vi.fn();
const integrations = vi.fn();

vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return {
    ...actual,
    useIntegrations: () => integrations(),
    useEffectiveLogin: (agentId: string, toolKey: string) => effective(agentId, toolKey),
    useAgentToolAccess: () => access(),
    useAgentToolAccessOptions: () => options(),
    useSetAgentToolAccess: () => ({ mutateAsync: setAccess, isPending: false }),
    useResetAgentToolAccess: () => ({ mutateAsync: reset, isPending: false }),
  };
});

vi.mock("@/components/personal-confirmation-notice", () => ({
  PersonalConfirmationNotice: () => <section aria-label="owner card" />,
}));

import { AgentToolAccessPanel } from "@/components/connections/agent-tool-access";

function renderPanel(mayManage = true, toolKeys = ["microsoft365"]) {
  const qc = new QueryClient();
  render(
    <QueryClientProvider client={qc}>
      <LanguageProvider>
        <AgentToolAccessPanel agentId="a1" toolKeys={toolKeys} mayManage={mayManage} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
}

const MS_ROW: AgentToolAccess = {
  toolKey: "microsoft365",
  integration: "microsoft365",
  label: "Microsoft 365",
  kind: "oauth",
  mode: "default",
  defaultMode: "user",
  oauthConnectionId: null,
  credentialId: null,
  targetLabel: null,
  targetOwnerName: null,
  targetMissing: false,
  needsConfirmation: false,
  confirmationReason: null,
};

function rows(ms: Partial<AgentToolAccess> = {}) {
  return {
    data: [
      { ...MS_ROW, ...ms },
      {
        toolKey: "odoo",
        integration: "odoo_mcp",
        label: "Odoo",
        kind: "credential",
        mode: "default",
        defaultMode: "organisation",
        oauthConnectionId: null,
        credentialId: null,
        targetLabel: null,
        targetOwnerName: null,
        targetMissing: false,
        needsConfirmation: false,
        confirmationReason: null,
      },
    ],
  };
}

describe("AgentToolAccessPanel", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "de");
    access.mockReturnValue(rows());
    options.mockReturnValue({
      data: [
        { kind: "user", id: null, label: "user", owner: null, ownerName: null },
        {
          kind: "oauth",
          id: "o1",
          label: "shared@acme.de",
          owner: "organisation",
          ownerName: null,
        },
        { kind: "oauth", id: "m1", label: "me@acme.de", owner: "me", ownerName: "Ich" },
        { kind: "oauth", id: "p1", label: "anna@acme.de", owner: "member", ownerName: "Anna" },
      ],
    });
    setAccess.mockReset();
    setAccess.mockResolvedValue({});
    reset.mockReset();
    effective.mockReset();
    effective.mockReturnValue({ data: undefined });
    integrations.mockReturnValue({ data: [] });
  });

  it("says a change of account takes effect at once (not part of a version)", () => {
    renderPanel();
    expect(screen.getByText("Wirkt sofort")).toBeInTheDocument();
  });

  it("shows only the agent's enabled tools, with the schedule hint", async () => {
    renderPanel();
    expect(await screen.findByLabelText("Zugang für Microsoft 365")).toBeInTheDocument();
    expect(screen.queryByLabelText("Zugang für Odoo")).not.toBeInTheDocument();
    expect(
      screen.getByText(
        "Bei geplanten Läufen wird das Konto der Person genutzt, die den Zeitplan angelegt hat.",
      ),
    ).toBeInTheDocument();
  });

  it("offers the user's context, organisation accesses and personal accounts", async () => {
    renderPanel();
    const select = await screen.findByLabelText("Zugang für Microsoft 365");
    const labels = Array.from((select as HTMLSelectElement).options).map((o) => o.textContent);
    expect(labels).toEqual([
      "Standard: im Kontext des Nutzers",
      "Im Kontext des Nutzers",
      "Organisation: shared@acme.de",
      "Dein Konto: me@acme.de",
      "Konto von Anna: anna@acme.de",
    ]);
  });

  it("warns before binding another person's account", async () => {
    renderPanel();
    fireEvent.change(await screen.findByLabelText("Zugang für Microsoft 365"), {
      target: { value: "oauth:p1" },
    });
    expect(await screen.findByText(/handeln dann mit dem Konto von Anna/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Trotzdem festlegen" }));
    await waitFor(() =>
      expect(setAccess).toHaveBeenCalledWith({
        toolKey: "microsoft365",
        body: { mode: "fixed", oauthConnectionId: "p1" },
      }),
    );
  });

  it("shares your own account only after you confirm it", async () => {
    renderPanel();
    fireEvent.change(await screen.findByLabelText("Zugang für Microsoft 365"), {
      target: { value: "oauth:m1" },
    });
    expect(
      await screen.findByText(
        "Wenn Kolleginnen und Kollegen mit diesem Agenten arbeiten, nutzt er dafür dein Konto me@acme.de.",
      ),
    ).toBeInTheDocument();
    expect(setAccess).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Konto freigeben" }));
    await waitFor(() =>
      expect(setAccess).toHaveBeenCalledWith({
        toolKey: "microsoft365",
        body: { mode: "fixed", oauthConnectionId: "m1", confirmShare: true },
      }),
    );
  });

  it("does not share your own account when you cancel", async () => {
    renderPanel();
    fireEvent.change(await screen.findByLabelText("Zugang für Microsoft 365"), {
      target: { value: "oauth:m1" },
    });
    fireEvent.click(await screen.findByRole("button", { name: "Abbrechen" }));
    await waitFor(() =>
      expect(screen.queryByText(/nutzt er dafür dein Konto/)).not.toBeInTheDocument(),
    );
    expect(setAccess).not.toHaveBeenCalled();
  });

  it("sets an organisation access and the user's context directly", async () => {
    renderPanel();
    const select = await screen.findByLabelText("Zugang für Microsoft 365");
    fireEvent.change(select, { target: { value: "oauth:o1" } });
    await waitFor(() =>
      expect(setAccess).toHaveBeenCalledWith({
        toolKey: "microsoft365",
        body: { mode: "fixed", oauthConnectionId: "o1" },
      }),
    );
    fireEvent.change(select, { target: { value: "user" } });
    await waitFor(() =>
      expect(setAccess).toHaveBeenCalledWith({ toolKey: "microsoft365", body: { mode: "user" } }),
    );
    fireEvent.change(select, { target: { value: "default" } });
    await waitFor(() => expect(reset).toHaveBeenCalledWith("microsoft365"));
  });

  it("asks the owner again before re-confirming their own binding", async () => {
    access.mockReturnValue(
      rows({
        mode: "fixed",
        oauthConnectionId: "m1",
        targetLabel: "me@acme.de",
        targetOwnerName: "Ich",
        needsConfirmation: true,
        confirmationReason: "agent_changed",
      }),
    );
    renderPanel();
    expect(
      await screen.findByText(
        "Der Agent hat sich geändert, seit dieser Zugang bestätigt wurde. Läufe, die ihn brauchen, schlagen fehl, bis er erneut bestätigt ist.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Bestätigen" }));
    expect(
      await screen.findByText(
        "Wenn Kolleginnen und Kollegen mit diesem Agenten arbeiten, nutzt er dafür dein Konto me@acme.de.",
      ),
    ).toBeInTheDocument();
    expect(setAccess).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Konto freigeben" }));
    await waitFor(() =>
      expect(setAccess).toHaveBeenCalledWith({
        toolKey: "microsoft365",
        body: { mode: "fixed", oauthConnectionId: "m1", confirmShare: true },
      }),
    );
  });

  it("points to the owner's card where a save would not confirm", async () => {
    access.mockReturnValue(
      rows({
        mode: "fixed",
        oauthConnectionId: "m1",
        targetLabel: "me@acme.de",
        targetOwnerName: "Ich",
        needsConfirmation: true,
        confirmationReason: "agent_changed",
        ownerConfirms: true,
      }),
    );
    renderPanel();
    expect(await screen.findByLabelText("owner card")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Bestätigen" })).not.toBeInTheDocument();
    expect(setAccess).not.toHaveBeenCalled();
  });

  it("sends nothing when the owner cancels the re-confirmation", async () => {
    access.mockReturnValue(
      rows({
        mode: "fixed",
        oauthConnectionId: "m1",
        targetLabel: "me@acme.de",
        targetOwnerName: "Ich",
        needsConfirmation: true,
        confirmationReason: "not_confirmed",
      }),
    );
    renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));
    fireEvent.click(await screen.findByRole("button", { name: "Abbrechen" }));
    await waitFor(() =>
      expect(screen.queryByText(/nutzt er dafür dein Konto/)).not.toBeInTheDocument(),
    );
    expect(setAccess).not.toHaveBeenCalled();
  });

  it("tells someone who cannot edit the agent to ask an administrator", async () => {
    access.mockReturnValue(
      rows({
        mode: "fixed",
        oauthConnectionId: "m1",
        targetLabel: "me@acme.de",
        targetOwnerName: "Ich",
        needsConfirmation: true,
        confirmationReason: "agent_changed",
      }),
    );
    renderPanel(false);
    expect(
      await screen.findByText(
        "Du kannst diesen Agenten nicht bearbeiten. Bitte wende dich an eine Administratorin bzw. einen Administrator oder an jemanden, der den Agenten bearbeiten darf.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Bestätigen" })).not.toBeInTheDocument();
  });

  it("lets an administrator confirm a colleague's binding without sharing their own", async () => {
    access.mockReturnValue(
      rows({
        mode: "fixed",
        oauthConnectionId: "p1",
        targetLabel: "anna@acme.de",
        targetOwnerName: "Anna",
        needsConfirmation: true,
        confirmationReason: "not_confirmed",
      }),
    );
    renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));
    await waitFor(() =>
      expect(setAccess).toHaveBeenCalledWith({
        toolKey: "microsoft365",
        body: { mode: "fixed", oauthConnectionId: "p1" },
      }),
    );
  });

  it("explains who can confirm when you cannot", async () => {
    access.mockReturnValue(
      rows({
        mode: "fixed",
        oauthConnectionId: "x9",
        targetLabel: "bob@acme.de",
        targetOwnerName: "Bob",
        needsConfirmation: true,
        confirmationReason: "agent_changed",
      }),
    );
    renderPanel();
    expect(
      await screen.findByText(
        "Bestätigen können der Besitzer des Kontos oder eine Administratorin bzw. ein Administrator.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Bestätigen" })).not.toBeInTheDocument();
  });

  it("is read-only without the right to change the agent", async () => {
    renderPanel(false);
    expect(await screen.findByLabelText("Zugang für Microsoft 365")).toBeDisabled();
  });

  it("shows the effective login with its source", async () => {
    effective.mockImplementation((_agent: string, toolKey: string) => ({
      data:
        toolKey === "odoo"
          ? {
              credentialId: "c1",
              credentialName: "Vertrieb",
              source: "department",
              reason: null,
              missing: [],
            }
          : {
              credentialId: "o1",
              credentialName: "me@acme.de",
              source: "own",
              reason: null,
              missing: [],
            },
    }));
    renderPanel(true, ["microsoft365", "odoo"]);
    expect(await screen.findByTestId("effective-login-odoo")).toHaveTextContent(
      "Nutzt Vertrieb – für die Abteilung freigegeben",
    );
    expect(screen.getByTestId("effective-login-microsoft365")).toHaveTextContent(
      "Nutzt in deinen Chats deinen eigenen Zugang me@acme.de",
    );
    expect(effective).toHaveBeenCalledWith("a1", "odoo");
  });

  it("names why no login can be used", async () => {
    integrations.mockReturnValue({
      data: [
        {
          name: "odoo_mcp",
          label: "Odoo",
          kind: "credential",
          credentialFields: [{ key: "url", label: "Adresse", kind: "url" }],
        },
      ],
    });
    effective.mockImplementation((_agent: string, toolKey: string) => ({
      data:
        toolKey === "odoo"
          ? {
              credentialId: "c1",
              credentialName: "Vertrieb",
              source: "department",
              reason: "incomplete",
              missing: ["url"],
            }
          : {
              credentialId: null,
              credentialName: null,
              source: null,
              reason: "ambiguous",
              missing: [],
            },
    }));
    renderPanel(true, ["microsoft365", "odoo"]);
    expect(await screen.findByTestId("effective-login-odoo")).toHaveTextContent(
      "Vertrieb ist unvollständig: Adresse fehlt",
    );
    expect(screen.getByTestId("effective-login-microsoft365")).toHaveTextContent(
      "Mehrere Zugänge freigegeben – wähle einen für diesen Agenten",
    );
  });

  it("says that the capa must be updated for the login", async () => {
    window.localStorage.setItem("oc8-lang", "de");
    effective.mockImplementation(() => ({
      data: {
        credentialId: "c1",
        credentialName: "Vertrieb",
        source: "department",
        reason: "update_required",
        missing: [],
      },
    }));
    renderPanel(true, ["odoo"]);
    expect(await screen.findByTestId("effective-login-odoo")).toHaveTextContent(
      "Vertrieb braucht die neue Version dieser Capa – bitte unter Capas aktualisieren, oder den von Hand gesetzten Startbefehl ändern",
    );
  });

  it("says that the chosen login is gone or a person's own", async () => {
    window.localStorage.setItem("oc8-lang", "de");
    effective.mockImplementation(() => ({
      data: {
        credentialId: null,
        credentialName: null,
        source: null,
        reason: "login_unusable",
        missing: [],
      },
    }));
    renderPanel(true, ["odoo"]);
    expect(await screen.findByTestId("effective-login-odoo")).toHaveTextContent(
      "Der gewählte Zugang ist gelöscht oder gehört einer Person – wähle einen anderen",
    );
  });

  it("says in English which login is chosen and when none is set up", async () => {
    window.localStorage.setItem("oc8-lang", "en");
    effective.mockImplementation((_agent: string, toolKey: string) => ({
      data:
        toolKey === "odoo"
          ? {
              credentialId: "c9",
              credentialName: "Shared",
              source: "agent",
              reason: null,
              missing: [],
            }
          : {
              credentialId: null,
              credentialName: null,
              source: null,
              reason: "not_configured",
              missing: [],
            },
    }));
    renderPanel(true, ["microsoft365", "odoo"]);
    expect(await screen.findByTestId("effective-login-odoo")).toHaveTextContent(
      "Uses Shared — chosen for this agent",
    );
    expect(screen.getByTestId("effective-login-microsoft365")).toHaveTextContent(
      "No login set up yet",
    );
  });

  it("says when the runtime refuses the agent's chosen login", async () => {
    effective.mockReturnValue({
      data: {
        credentialId: null,
        credentialName: null,
        source: null,
        reason: "binding_needs_confirmation",
        missing: [],
      },
    });
    renderPanel(true, ["odoo"]);
    expect(await screen.findByTestId("effective-login-odoo")).toHaveTextContent(
      "Der für diesen Agenten gewählte Zugang ist nicht bestätigt – Läufe lehnen ihn ab",
    );
  });
});

// The Copilot's template suggestion (`template_suggestion` part): a card with
// the primary candidate -- avatar, name, role, summary, where it comes from,
// what it brings and what a copy leaves out -- and the one fitting action:
// use it (the hire dialog opens with it picked), install it first, ask an
// admin, or start from scratch.
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { CatalogItemDTO } from "@/lib/hooks-agent-templates";

const m = vi.hoisted(() => ({
  dialogProps: null as null | Record<string, unknown>,
  install: vi.fn(),
  installPending: false,
}));

vi.mock("@/lib/i18n", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/i18n")>();
  const t = (en: string, de?: string) => de ?? en;
  return { ...actual, useT: () => t };
});
vi.mock("@tanstack/react-router", () => ({
  Link: ({ children, params }: { children: React.ReactNode; params?: { id?: string } }) => (
    <a href={`/agents/${params?.id ?? ""}`}>{children}</a>
  ),
}));
vi.mock("@/components/new-agent-dialog", () => ({
  NewAgentDialog: (props: Record<string, unknown>) => {
    m.dialogProps = props;
    return props.open ? <div data-testid="new-agent-dialog" /> : null;
  },
}));
vi.mock("@/lib/hooks-agent-templates", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/hooks-agent-templates")>()),
  useInstallTemplateCapa: () => ({ mutateAsync: m.install, isPending: m.installPending }),
}));

import { TemplateSuggestionCard } from "@/components/conversation/template-suggestion-card";

type Candidate = CatalogItemDTO & { score: number };

function candidate(over: Partial<Candidate> = {}): Candidate {
  return {
    kind: "agent",
    id: "ag1",
    label: "Rechnungsprüfer",
    roleTitle: "Buchhaltung",
    summary: "Prüft jeden Morgen die offenen Rechnungen.",
    avatarSeed: "seed-ivy",
    scope: "department",
    departmentName: "Finanzen",
    sharedBy: null,
    systems: ["odoo", "gmail"],
    hasTriggers: true,
    knowledgeDropped: 2,
    skillsDropped: 1,
    requiresInstall: false,
    canInstall: false,
    triggerToken: null,
    score: 0.9,
    ...over,
  };
}

beforeEach(() => {
  m.dialogProps = null;
  m.install.mockReset();
  m.installPending = false;
});

describe("TemplateSuggestionCard", () => {
  it("shows the primary candidate: name, role, summary, source, systems, triggers, dropped note", () => {
    const { container } = render(
      <TemplateSuggestionCard
        candidates={[candidate(), candidate({ id: "ag2", label: "Mahnwesen" })]}
        onSend={vi.fn()}
      />,
    );
    expect(screen.getByRole("heading", { name: "Rechnungsprüfer" })).toBeInTheDocument();
    expect(screen.getByText("Buchhaltung")).toBeInTheDocument();
    expect(screen.getByText("Prüft jeden Morgen die offenen Rechnungen.")).toBeInTheDocument();
    expect(screen.getByText("Agent")).toBeInTheDocument();
    expect(screen.getByText("odoo, gmail")).toBeInTheDocument();
    expect(screen.getByText("Mit Auslösern")).toBeInTheDocument();
    expect(
      screen.getByText("2 Wissensquellen, 1 Skills nicht übernommen — kein Zugriff"),
    ).toBeInTheDocument();
    // The avatar, drawn from the candidate's seed.
    expect(container.querySelector("svg, img")).not.toBeNull();
    // The other candidates are offered to switch to.
    fireEvent.click(screen.getByRole("button", { name: "Mahnwesen" }));
    expect(screen.getByRole("heading", { name: "Mahnwesen" })).toBeInTheDocument();
  });

  it("badges capas and shared agents by where they come from", () => {
    const { rerender } = render(
      <TemplateSuggestionCard
        candidates={[candidate({ kind: "agent_shared", sharedBy: "Ada Lovelace" })]}
        onSend={vi.fn()}
      />,
    );
    expect(screen.getByText("Geteilt von Ada Lovelace")).toBeInTheDocument();
    rerender(
      <TemplateSuggestionCard
        candidates={[candidate({ kind: "capa_installed", knowledgeDropped: 0, skillsDropped: 0 })]}
        onSend={vi.fn()}
      />,
    );
    expect(screen.getByText("Capa")).toBeInTheDocument();
    expect(screen.queryByText(/nicht übernommen/)).not.toBeInTheDocument();
  });

  it("yes opens the hire dialog with the template picked and confirms the hire in the chat", () => {
    const onSend = vi.fn();
    render(<TemplateSuggestionCard candidates={[candidate()]} onSend={onSend} />);
    expect(screen.queryByTestId("new-agent-dialog")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Ja, als Vorlage nutzen" }));
    expect(screen.getByTestId("new-agent-dialog")).toBeInTheDocument();
    expect(m.dialogProps?.initialTemplate).toEqual({ kind: "agent", id: "ag1" });
    act(() => {
      (m.dialogProps?.onHired as (a: { id: string; name: string }) => void)({
        id: "new1",
        name: "Rechnungsprüferin",
      });
    });
    expect(onSend).toHaveBeenCalledWith("Ich habe Rechnungsprüferin aus der Vorlage angelegt.");
    expect(screen.getByRole("link", { name: /Rechnungsprüferin/ })).toHaveAttribute(
      "href",
      "/agents/new1",
    );
    expect(
      screen.queryByRole("button", { name: "Ja, als Vorlage nutzen" }),
    ).not.toBeInTheDocument();
  });

  it("no sends the from-scratch text", () => {
    const onSend = vi.fn();
    render(<TemplateSuggestionCard candidates={[candidate()]} onSend={onSend} />);
    fireEvent.click(screen.getByRole("button", { name: "Nein, von vorn anfangen" }));
    expect(onSend).toHaveBeenCalledWith("Nein, lass uns von vorn anfangen.");
  });

  it("an installable capa is installed first, then opened as an installed template", async () => {
    m.install.mockResolvedValue({ capaId: "capa-9" });
    render(
      <TemplateSuggestionCard
        candidates={[
          candidate({
            kind: "capa_available",
            id: "oc8.invoice-agent",
            requiresInstall: true,
            canInstall: true,
          }),
        ]}
        onSend={vi.fn()}
      />,
    );
    expect(
      screen.queryByRole("button", { name: "Ja, als Vorlage nutzen" }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Installieren und als Vorlage nutzen" }));
    await waitFor(() => expect(screen.getByTestId("new-agent-dialog")).toBeInTheDocument());
    expect(m.install).toHaveBeenCalledWith("oc8.invoice-agent");
    expect(m.dialogProps?.initialTemplate).toEqual({ kind: "capa_installed", id: "capa-9" });
  });

  it("a capa only an admin may install asks for one and says so", () => {
    const onSend = vi.fn();
    render(
      <TemplateSuggestionCard
        candidates={[
          candidate({
            kind: "capa_available",
            id: "oc8.x",
            requiresInstall: true,
            canInstall: false,
          }),
        ]}
        onSend={onSend}
      />,
    );
    expect(screen.getByText("Diese Vorlage muss ein Admin installieren.")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Installieren und als Vorlage nutzen" }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Admin fragen" }));
    expect(onSend).toHaveBeenCalledWith(
      "Ich möchte die Vorlage Rechnungsprüfer nutzen, sie muss aber ein Admin installieren.",
    );
  });

  it("read-only shows no actions", () => {
    render(<TemplateSuggestionCard candidates={[candidate()]} onSend={vi.fn()} readOnly />);
    expect(screen.queryByRole("button", { name: "Ja, als Vorlage nutzen" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Nein, von vorn anfangen" })).toBeNull();
  });
});

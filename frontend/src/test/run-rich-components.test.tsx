// The rich-answer layouts (agent-control spec §7): what they render, what
// they refuse, and that nothing from the model becomes markup or a class.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import { RUN_COMPONENT_REGISTRY, RunComponents } from "@/components/run-record-card";
import {
  DocumentBox,
  ProgressBars,
  StatusCards,
  StepsFlow,
  toneOf,
} from "@/components/run-rich-components";

function wrap(node: ReactNode) {
  return render(<QueryClientProvider client={new QueryClient()}>{node}</QueryClientProvider>);
}

describe("registry", () => {
  it("registers the four layouts the backend catalogue holds", () => {
    expect(RUN_COMPONENT_REGISTRY.document).toBe(DocumentBox);
    expect(RUN_COMPONENT_REGISTRY.status_cards).toBe(StatusCards);
    expect(RUN_COMPONENT_REGISTRY.progress_bars).toBe(ProgressBars);
    expect(RUN_COMPONENT_REGISTRY.steps_flow).toBe(StepsFlow);
  });
});

describe("DocumentBox", () => {
  it("shows the title, renders the body as markdown and copies the raw text", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    wrap(
      <DocumentBox
        props={{ title: "OPI - System Prompt", body: "## Rolle\n\nDu bist **OPI**." }}
      />,
    );
    expect(screen.getByText("OPI - System Prompt")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Rolle" })).toBeInTheDocument();
    expect(screen.getByText("OPI").tagName).toBe("STRONG");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy document" }));
    });
    expect(writeText).toHaveBeenCalledWith("## Rolle\n\nDu bist **OPI**.");
  });

  it("opens in full and closes with Escape", () => {
    wrap(<DocumentBox props={{ title: "Draft", body: "Hello" }} />);
    fireEvent.click(screen.getByRole("button", { name: "Open full view" }));
    expect(screen.getByRole("dialog", { name: "Draft" })).toBeInTheDocument();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("keeps HTML in the body as text and turns no javascript: link into a link", () => {
    const { container } = wrap(
      <DocumentBox
        props={{
          title: "<img src=x onerror=alert(1)>",
          body: '<script>alert(1)</script>\n\n<img src=x onerror="alert(1)">\n\n[click](javascript:alert(1))',
        }}
      />,
    );
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("a")).toBeNull();
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
  });

  it("renders nothing without a body", () => {
    const { container } = wrap(<DocumentBox props={{ title: "x" }} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("StatusCards", () => {
  it("tints each card by its tone and shows pill, title, subtitle and items", () => {
    render(
      <StatusCards
        props={{
          cards: [
            {
              tone: "ok",
              label: "Akzeptiert",
              title: "Mitarbeiterzuweisung",
              subtitle: "Phase 75",
              items: [{ title: "opaas_ticket_analysis", subtitle: "Technische Analyse" }],
            },
            { tone: "warn", label: "Offen", title: "3 Unklarheiten" },
          ],
        }}
      />,
    );
    const [ok, warn] = screen
      .getAllByText(/Mitarbeiterzuweisung|3 Unklarheiten/)
      .map((el) => el.closest("[data-tone]") as HTMLElement);
    expect(ok.dataset.tone).toBe("ok");
    expect(ok.className).toContain("--tone-ok-bg");
    expect(within(ok).getByText("Akzeptiert")).toBeInTheDocument();
    expect(within(ok).getByText("opaas_ticket_analysis")).toBeInTheDocument();
    expect(warn.dataset.tone).toBe("warn");
  });

  it("never takes a tone from the model as a class name", () => {
    expect(toneOf("ok")).toBe("ok");
    expect(toneOf("bg-red-500 hidden")).toBe("info");
    expect(toneOf("__proto__")).toBe("info");
    expect(toneOf("constructor")).toBe("info");
    expect(toneOf(undefined)).toBe("info");
    render(<StatusCards props={{ cards: [{ tone: "fixed inset-0", title: "T" }] }} />);
    const card = screen.getByText("T").closest("[data-tone]") as HTMLElement;
    expect(card.dataset.tone).toBe("info");
    expect(card.className).not.toContain("inset-0");
  });

  it("shows at most four cards and drops malformed ones", () => {
    render(
      <StatusCards
        props={{
          cards: [
            { title: "1" },
            { title: 2 },
            "x",
            { title: "3" },
            { title: "4" },
            { title: "5" },
            { title: "6" },
          ],
        }}
      />,
    );
    expect(screen.getByText("1")).toBeInTheDocument();
    expect(screen.queryByText("2")).toBeNull();
    expect(screen.getByText("5")).toBeInTheDocument();
    expect(screen.queryByText("6")).toBeNull();
  });
});

describe("ProgressBars", () => {
  it("scales the bars to the largest value and sums the total", () => {
    render(
      <ProgressBars
        props={{
          title: "Geschätzter Tokenbedarf",
          rows: [
            { label: "System Prompt", value: 800, display: "~800 Tokens" },
            { label: "Triage", value: 400 },
          ],
          unit: "Tokens",
          total_label: "Alle zusammen",
        }}
      />,
    );
    expect(screen.getByText("~800 Tokens")).toBeInTheDocument();
    const bars = screen.getAllByRole("progressbar");
    expect((bars[0].firstElementChild as HTMLElement).style.width).toBe("100%");
    expect((bars[1].firstElementChild as HTMLElement).style.width).toBe("50%");
    expect(screen.getByTestId("progress-total")).toHaveTextContent("Alle zusammen");
    expect(screen.getByTestId("progress-total")).toHaveTextContent(/1[.,]?200 Tokens/);
  });

  it("caps a value over `max` and drops negative or non-numeric rows", () => {
    render(
      <ProgressBars
        props={{
          max: 10,
          rows: [
            { label: "over", value: 20 },
            { label: "neg", value: -1 },
            { label: "text", value: "5" },
          ],
        }}
      />,
    );
    const bars = screen.getAllByRole("progressbar");
    expect(bars).toHaveLength(1);
    expect((bars[0].firstElementChild as HTMLElement).style.width).toBe("100%");
    expect(screen.queryByTestId("progress-total")).toBeNull();
  });
});

describe("StepsFlow", () => {
  it("lists the steps in order with arrows and ends in tinted branches", () => {
    const { container } = render(
      <StepsFlow
        props={{
          title: "Ablauf",
          steps: [
            { title: "opaas_ticket_triage", detail: "Zentraler Arbeitsablauf" },
            { title: "validation" },
          ],
          branches: [
            { tone: "ok", label: "Akzeptiert", title: "Analyse" },
            { tone: "warn", label: "Abgewiesen", title: "Begründung" },
          ],
        }}
      />,
    );
    const steps = container.querySelectorAll("ol > li");
    expect([...steps].map((li) => li.textContent)).toEqual([
      "opaas_ticket_triageZentraler Arbeitsablauf",
      "validation",
    ]);
    const outcomes = screen.getByRole("list", { name: "Outcomes" });
    expect(
      within(outcomes)
        .getAllByRole("listitem")
        .map((el) => el.dataset.tone),
    ).toEqual(["ok", "warn"]);
  });
});

describe("RunComponents", () => {
  it("renders a rich layout through the registry", () => {
    wrap(
      <RunComponents
        components={[{ componentKey: "status_cards", props: { cards: [{ title: "Fertig" }] } }]}
      />,
    );
    expect(screen.getByText("Fertig")).toBeInTheDocument();
  });
});

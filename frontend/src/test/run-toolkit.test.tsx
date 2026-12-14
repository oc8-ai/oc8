// The shared display toolkit (agent-control spec §7, follow-up): every layout
// renders its props, refuses what it cannot read without breaking, and never
// turns model text into markup, a class name or a link it did not build.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, renderHook, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

const download = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  downloadFileAttachment: download,
}));

import { useTimelineRuns } from "@/components/conversation/timeline-runs";
import { RUN_COMPONENT_REGISTRY, RunComponents } from "@/components/run-record-card";
import { cellNumber } from "@/components/run-data-table";
import { deltaDirection, lineDiff } from "@/components/run-toolkit";
import type { LiveRunDTO } from "@/lib/conversation-api";
import type { RunComponentDTO } from "@/lib/hooks";

function wrap(node: ReactNode) {
  return render(<QueryClientProvider client={new QueryClient()}>{node}</QueryClientProvider>);
}

function one(componentKey: string, props: Record<string, unknown>) {
  return wrap(<RunComponents components={[{ componentKey, props }]} />);
}

/** A valid example of every layout, as the backend would hand it on. */
const GALLERY: RunComponentDTO[] = [
  {
    componentKey: "callout",
    props: { tone: "warning", title: "Achtung", body: "Vor dem **Lauf** klären." },
  },
  {
    componentKey: "key_value",
    props: { groups: [{ title: "Odoo", items: [{ label: "Modell", value: "helpdesk.ticket" }] }] },
  },
  {
    componentKey: "stat_tiles",
    props: { tiles: [{ label: "Umsatz", value: "600.000 €", delta: "+12 %", trend: "up" }] },
  },
  {
    componentKey: "checklist",
    props: {
      items: [
        { text: "Zugang", state: "done" },
        { text: "Regeln", state: "blocked", note: "fehlt" },
      ],
    },
  },
  { componentKey: "timeline", props: { events: [{ date: "01.12.", title: "Start", tone: "ok" }] } },
  {
    componentKey: "comparison",
    props: {
      options: [
        { name: "Cilium", pros: ["eBPF"], recommended: true },
        { name: "Calico", cons: ["iptables"] },
      ],
    },
  },
  {
    componentKey: "cards_grid",
    props: {
      cards: [
        {
          title: "OPI",
          badges: ["aktiv"],
          body: "*Dispatcher*",
          link: { kind: "agent", id: "a-1" },
        },
      ],
    },
  },
  {
    componentKey: "tabs",
    props: {
      sections: [
        { title: "Kurz", body: "Eins" },
        { title: "Lang", component: { component_key: "quote", props: { text: "Zitat im Tab" } } },
      ],
    },
  },
  { componentKey: "accordion", props: { sections: [{ title: "Details", body: "Ausgeklappt" }] } },
  { componentKey: "code", props: { code: "SELECT 1", language: "sql", filename: "query.sql" } },
  { componentKey: "diff", props: { before: "a\nb", after: "a\nc" } },
  { componentKey: "pie_chart", props: { labels: ["A", "B"], values: [3, 1], donut: true } },
  {
    componentKey: "bar_chart",
    props: {
      labels: ["Q1", "Q2"],
      series: [
        { name: "x", values: [1, 2] },
        { name: "y", values: [3, 4] },
      ],
      stacked: true,
    },
  },
  { componentKey: "quote", props: { text: "Wer misst, misst Mist.", source: "Volksmund" } },
  { componentKey: "divider", props: { label: "Anhang" } },
  {
    componentKey: "tree",
    props: {
      root: {
        title: "Du privat",
        children: [
          {
            title: "Holding",
            tone: "warn",
            children: [{ title: "OPaaS" }, { title: "Ginkgo" }, { title: "GmbH 3" }],
          },
        ],
      },
      footnote: [{ title: "Später zusätzlich" }],
      caption: "Angestrebte Struktur",
    },
  },
  {
    componentKey: "data_table",
    props: {
      columns: [
        { key: "n", label: "Name" },
        { key: "b", label: "Betrag", format: "currency" },
      ],
      rows: [
        { n: "B", b: "10" },
        { n: "A", b: "2" },
      ],
      row_tones: ["warn", null],
    },
  },
];

describe("the toolkit", () => {
  it("has a renderer for every layout of the gallery", () => {
    for (const c of GALLERY)
      expect(RUN_COMPONENT_REGISTRY[c.componentKey], c.componentKey).toBeTypeOf("function");
  });

  it("renders the whole gallery without a fallback", () => {
    const { container } = wrap(<RunComponents components={GALLERY} />);
    expect(container.querySelector('[data-component="fallback"]')).toBeNull();
    expect(screen.getByRole("note")).toHaveTextContent("Vor dem Lauf klären.");
    expect(screen.getByText("Zugang").closest("li")).toHaveAttribute("data-state", "done");
    expect(screen.getByText("Recommended")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "OPI" })).toHaveAttribute("href", "/agents/a-1");
    expect(screen.getByText("query.sql")).toBeInTheDocument();
    expect(container.querySelectorAll("[data-stack]")).toHaveLength(4);
  });

  it("switches tabs with a click and draws the nested layout", () => {
    one("tabs", GALLERY[7].props);
    expect(screen.getByText("Eins")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Lang" }));
    expect(screen.getByText("Zitat im Tab")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Lang" })).toHaveAttribute("aria-selected", "true");
  });

  it("shows a nested tabs layout as text, never a third level", () => {
    const { container } = one("tabs", {
      sections: [{ title: "T", component: { component_key: "tabs", props: { title: "deep" } } }],
    });
    expect(container.querySelector('[data-component="fallback"]')).not.toBeNull();
    expect(screen.getAllByRole("tablist")).toHaveLength(1);
  });

  it("draws a tree wide with a fan and narrow as an indented list", () => {
    const { container } = one("tree", GALLERY[15].props);
    const wide = container.querySelector('[data-layout="wide"]') as HTMLElement;
    const narrow = container.querySelector('[data-layout="narrow"]') as HTMLElement;
    expect(within(wide).getByText("GmbH 3")).toBeInTheDocument();
    expect(within(narrow).getByText("GmbH 3")).toBeInTheDocument();
    expect(within(wide).getByText("Holding").closest("[data-tone]")).toHaveAttribute(
      "data-tone",
      "warn",
    );
    expect(screen.getByText("Später zusätzlich").closest("[data-tone]")).toHaveAttribute(
      "data-tone",
      "muted",
    );
    expect(screen.getByText("Angestrebte Struktur")).toBeInTheDocument();
  });

  it("formats, tints and sorts a table", () => {
    one("data_table", GALLERY[16].props);
    const rows = () =>
      screen
        .getAllByRole("row")
        .slice(1)
        .map((r) => r.textContent);
    expect(rows()[0]).toMatch(/^B10[.,]00$/);
    expect(screen.getAllByRole("row")[1]).toHaveAttribute("data-tone", "warn");
    fireEvent.click(screen.getByRole("button", { name: /Betrag/ }));
    expect(rows()[0]).toMatch(/^A2[.,]00$/);
    fireEvent.click(screen.getByRole("button", { name: /Betrag/ }));
    expect(rows()[0]).toMatch(/^B/);
  });

  it("reads numbers the way people write them", () => {
    expect(cellNumber("1.234,5")).toBe(1234.5);
    expect(cellNumber("1,234.50 €")).toBe(1234.5);
    expect(cellNumber("12 %")).toBe(12);
    expect(cellNumber("n/a")).toBeNull();
  });

  it("draws a tile's arrow from the delta's sign and colours it by tone", () => {
    expect(["+12 %", "−8", "-3", "+0,6 h", "±0", "0 %", "+0.0", "12"].map(deltaDirection)).toEqual([
      "up",
      "down",
      "down",
      "up",
      "flat",
      "flat",
      "flat",
      "flat",
    ]);
    const { container } = one("stat_tiles", {
      tiles: [
        { label: "Offene Tickets", value: "37", delta: "−8", tone: "good" },
        { label: "Antwortzeit", value: "3,4 h", delta: "+0,6 h", tone: "bad" },
        { label: "Umsatz", value: "48.200 €", delta: "+12 %", trend: "up" },
        { label: "Läufe", value: "1.204", delta: "±0" },
      ],
    });
    const deltas = [...container.querySelectorAll("[data-direction]")].map((d) => [
      d.getAttribute("data-direction"),
      d.getAttribute("data-tone"),
    ]);
    expect(deltas).toEqual([
      ["down", "good"],
      ["up", "bad"],
      ["up", "good"],
      ["flat", "neutral"],
    ]);
  });

  it("diffs lines", () => {
    expect(lineDiff("a\nb", "a\nc").map((l) => l.kind)).toEqual(["same", "del", "add"]);
  });
});

describe("safety", () => {
  it("keeps markup as text and builds no link from model text", () => {
    const { container } = wrap(
      <RunComponents
        components={[
          {
            componentKey: "callout",
            props: { body: "<img src=x onerror=alert(1)> [x](javascript:alert(1))" },
          },
          {
            componentKey: "cards_grid",
            props: {
              cards: [
                { title: "<script>alert(1)</script>", link: { kind: "agent", id: "../../admin" } },
              ],
            },
          },
          { componentKey: "quote", props: { text: "<b>bold?</b>" } },
          {
            componentKey: "code",
            props: { code: "```\n<script>x</script>\n```", language: "html" },
          },
        ]}
      />,
    );
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    expect(container.querySelector("a")).toBeNull();
    expect(screen.getByText("<script>alert(1)</script>")).toBeInTheDocument();
  });

  it("takes no tone, format or alignment from the model as a class", () => {
    const { container } = wrap(
      <RunComponents
        components={[
          { componentKey: "callout", props: { tone: "fixed inset-0", body: "x" } },
          { componentKey: "tree", props: { root: { title: "r", tone: "__proto__" } } },
          {
            componentKey: "data_table",
            props: {
              columns: [{ key: "a", label: "A", align: "hidden", format: "constructor" }],
              rows: [{ a: "1" }],
              row_tones: ["bg-red-500"],
            },
          },
        ]}
      />,
    );
    expect(container.innerHTML).not.toContain("inset-0");
    expect(container.innerHTML).not.toContain("bg-red-500");
    expect(container.querySelector('[data-component="callout"]')).toHaveAttribute(
      "data-tone",
      "info",
    );
    for (const node of screen.getAllByText("r"))
      expect(node.closest("[data-tone]")).toHaveAttribute("data-tone", "neutral");
  });

  it("loads no image from a non-https URL and fetches a file id with the token", async () => {
    const { container } = one("image", { url: "javascript:alert(1)" });
    expect(container.querySelector("img, button")).toBeNull();
    download.mockResolvedValue(new Blob(["x"], { type: "image/png" }));
    URL.createObjectURL = vi.fn(() => "blob:ok");
    URL.revokeObjectURL = vi.fn();
    one("image", { file_id: "00000000-0000-4000-8000-000000000001", alt: "Diagramm" });
    await act(async () => {});
    expect(download).toHaveBeenCalledWith("00000000-0000-4000-8000-000000000001");
    expect(await screen.findByRole("img", { name: "Diagramm" })).toHaveAttribute("src", "blob:ok");
  });

  it("asks before loading an https image", () => {
    one("image", { url: "https://example.com/a.png", alt: "a" });
    expect(screen.queryByRole("img")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /example.com/ }));
    expect(screen.getByRole("img", { name: "a" })).toHaveAttribute("referrerpolicy", "no-referrer");
  });

  it("falls back to plain text for unreadable props instead of breaking", () => {
    const { container } = wrap(
      <RunComponents
        components={[
          { componentKey: "pie_chart", props: { labels: "not a list", values: { a: 1 } } },
          { componentKey: "stat_tiles", props: { tiles: null } },
          { componentKey: "tree", props: { root: "just text" } },
          { componentKey: "callout", props: { body: "still here" } },
        ]}
      />,
    );
    expect(screen.getByText("still here")).toBeInTheDocument();
    expect(container.querySelectorAll("section").length).toBeGreaterThan(0);
  });
});

describe("the Live tab", () => {
  it("renders an agent run's components exactly as the chat does", () => {
    const run: LiveRunDTO = {
      id: "r1",
      state: "done",
      source: "cron",
      createdAt: "2026-12-12T09:00:00Z",
      trigger: { kind: "cron", label: null },
      output: "Fertig",
      steps: 2,
      toolCalls: [],
      stepTimings: [],
      startedBy: null,
      redacted: false,
      renderedComponents: [GALLERY[3], GALLERY[15]],
    };
    const qc = new QueryClient();
    const { result } = renderHook(() => useTimelineRuns([run], "a1", new Set()), {
      wrapper: ({ children }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>,
    });
    const view = result.current.r1;
    expect(view.components).toEqual([GALLERY[3], GALLERY[15]]);
    render(
      <QueryClientProvider client={qc}>
        <RunComponents components={view.components} />
      </QueryClientProvider>,
    );
    expect(screen.getByText("Regeln").closest("li")).toHaveAttribute("data-state", "blocked");
    expect(screen.getAllByText("Ginkgo").length).toBeGreaterThan(0);
  });
});

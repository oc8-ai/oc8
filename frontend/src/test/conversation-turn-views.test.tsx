import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

// The connection notice links through the router (no full page reload). Stub
// its Link as an anchor that renders the href it would navigate to.
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({
      children,
      to,
      params,
      search,
    }: {
      children?: React.ReactNode;
      to: string;
      params?: Record<string, string>;
      search?: Record<string, string>;
    }) => {
      const path = to.replace(/\$(\w+)/g, (_, key: string) => params?.[key] ?? "");
      const query = search ? `?${new URLSearchParams(search).toString()}` : "";
      return <a href={`${path}${query}`}>{children}</a>;
    },
  };
});
vi.mock("@/lib/conversation-api", async (orig) => ({
  ...(await orig<typeof import("@/lib/conversation-api")>()),
  useTurnRun: () => ({ data: undefined }),
  useMessageFeedback: () => ({ mutate: vi.fn() }),
}));

import { AssistantTurn } from "@/components/conversation/assistant-turn";
import { UserTurn } from "@/components/conversation/user-turn";
import type { ChatMessageDTO } from "@/lib/hooks-chat";

const base: ChatMessageDTO = {
  id: "m",
  sessionId: "s",
  role: "assistant",
  content: "",
  runId: null,
  renderedComponents: [],
  createdAt: "2026-11-08T09:00:00Z",
  attachments: [],
  mode: null,
  contextRefs: [],
  authorMemberId: null,
  authorName: null,
  replyToId: "u1",
};

function wrap(ui: React.ReactElement) {
  return render(<QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>);
}

describe("UserTurn", () => {
  it("shows mode, context chips and the author only when it is not the viewer", () => {
    const message = {
      ...base,
      id: "u1",
      role: "user" as const,
      content: "Plan the rollout",
      mode: "plan",
      contextRefs: [{ kind: "knowledge_base", id: "kb", label: "Handbook" }],
      authorMemberId: "other",
      authorName: "Ada",
    };
    const { rerender } = wrap(
      <UserTurn
        turn={{ kind: "user", key: "u1", message }}
        viewerMemberId="me"
        canEdit={false}
        onEdit={vi.fn()}
      />,
    );
    expect(screen.getByText("/plan")).toBeInTheDocument();
    expect(screen.getByText("Handbook")).toBeInTheDocument();
    expect(screen.getByText("Ada")).toBeInTheDocument();
    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <UserTurn
          turn={{ kind: "user", key: "u1", message }}
          viewerMemberId="other"
          canEdit={false}
          onEdit={vi.fn()}
        />
      </QueryClientProvider>,
    );
    expect(screen.queryByText("Ada")).toBeNull();
  });

  it("rises once for a message just sent, and not for history or on re-render", () => {
    const message = { ...base, id: "u9", role: "user" as const, content: "hello there" };
    const turn = { kind: "user" as const, key: "u9", message };
    const props = { viewerMemberId: null, canEdit: false, onEdit: vi.fn() };
    const history = wrap(<UserTurn turn={turn} {...props} />);
    expect(screen.getByRole("article")).not.toHaveClass("own-rise");
    expect(screen.getByRole("article")).toHaveClass("turn-in");
    history.unmount();

    const { rerender } = wrap(<UserTurn turn={turn} fresh {...props} />);
    expect(screen.getByRole("article")).toHaveClass("own-rise");
    // The send landing flips `fresh` off; the element must not lose or replay it.
    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <UserTurn turn={turn} {...props} />
      </QueryClientProvider>,
    );
    expect(screen.getByRole("article")).toHaveClass("own-rise");
  });

  it("offers Edit and resend only when allowed", () => {
    const onEdit = vi.fn();
    const message = { ...base, id: "u1", role: "user" as const, content: "typo here" };
    wrap(
      <UserTurn
        turn={{ kind: "user", key: "u1", message }}
        viewerMemberId={null}
        canEdit
        onEdit={onEdit}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /Edit and resend/ }));
    expect(onEdit).toHaveBeenCalledWith("typo here");
  });

  // Only text a member typed is theirs to link (ruling R23): a follow-up
  // bubble is written by the copilot, so its links are never clickable.
  const URL_TEXT = "[the deal](https://odoo.acme.de/odoo/sale.order/42)";

  it("keeps a member's own link clickable", () => {
    const message = {
      ...base,
      id: "u1",
      role: "user" as const,
      content: URL_TEXT,
      authorMemberId: "me",
      authorName: "Me",
    };
    wrap(
      <UserTurn
        turn={{ kind: "user", key: "u1", message }}
        viewerMemberId="me"
        canEdit={false}
        onEdit={vi.fn()}
      />,
    );
    expect(screen.getByRole("link", { name: /the deal/ })).toHaveAttribute(
      "href",
      "https://odoo.acme.de/odoo/sale.order/42",
    );
  });

  it("renders a follow-up bubble's link as plain text", () => {
    const message = { ...base, id: "f1", role: "followup" as const, content: URL_TEXT };
    wrap(
      <UserTurn
        turn={{ kind: "user", key: "f1", message }}
        viewerMemberId="me"
        canEdit={false}
        onEdit={vi.fn()}
      />,
    );
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText(/the deal/)).toBeInTheDocument();
  });

  it("renders a user turn without a member author with plain-text links", () => {
    const message = { ...base, id: "u2", role: "user" as const, content: URL_TEXT };
    wrap(
      <UserTurn
        turn={{ kind: "user", key: "u2", message }}
        viewerMemberId="me"
        canEdit={false}
        onEdit={vi.fn()}
      />,
    );
    expect(screen.queryByRole("link")).toBeNull();
  });
});

describe("AssistantTurn", () => {
  it("switches between regenerated answers with ‹ 1/2 ›", () => {
    const a1 = { ...base, id: "a1", content: "First answer" };
    const a2 = { ...base, id: "a2", content: "Second answer" };
    wrap(
      <AssistantTurn
        sessionId="s"
        turn={{ kind: "assistant", key: "k", replyToId: "u1", variants: [a1, a2], liveRunId: null }}
      />,
    );
    expect(screen.getByText("Second answer")).toBeInTheDocument();
    expect(screen.getByText("2/2")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Previous answer/ }));
    expect(screen.getByText("First answer")).toBeInTheDocument();
  });

  it("streams the live run's answer and offers no actions until done", () => {
    wrap(
      <AssistantTurn
        sessionId="s"
        turn={{ kind: "assistant", key: "k", replyToId: "u1", variants: [], liveRunId: "r1" }}
        run={{
          id: "r1",
          agentId: "a",
          state: "running",
          phase: null,
          output: null,
          steps: 1,
          toolCalls: [],
          taskId: null,
          question: null,
          renderedComponents: [],
          liveAnswer: "Partial",
        }}
      />,
    );
    expect(screen.getByText("Partial")).toBeInTheDocument();
    expect(screen.getByTestId("stream-tail")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Copy answer/ })).toBeNull();
  });

  it("offers to connect the account a tool call needed", () => {
    wrap(
      <AssistantTurn
        sessionId="s"
        turn={{ kind: "assistant", key: "k", replyToId: "u1", variants: [], liveRunId: "r1" }}
        run={{
          id: "r1",
          agentId: "a1",
          state: "done",
          phase: null,
          output: "done",
          steps: 1,
          toolCalls: [],
          taskId: null,
          question: null,
          renderedComponents: [],
          connectionRequired: {
            integration: "microsoft365",
            provider: "microsoft",
            label: "Microsoft 365",
            reason: "not_connected",
          },
        }}
      />,
    );
    expect(
      screen.getByText("For this task the agent needs your Microsoft account."),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Connect now →" })).toHaveAttribute(
      "href",
      "/connections?connect=microsoft365",
    );
  });

  it("renders sources and the cards slot", () => {
    const a1 = {
      ...base,
      id: "a1",
      content: "See [1].",
      parts: [
        {
          type: "sources",
          items: [
            {
              n: 1,
              title: "VAT",
              url: "https://gov.test/vat",
              favicon: null,
              snippet: "",
              kind: "web",
            },
          ],
        },
      ],
    };
    wrap(
      <AssistantTurn
        sessionId="s"
        turn={{ kind: "assistant", key: "k", replyToId: "u1", variants: [a1], liveRunId: null }}
        cards={<div>approval card</div>}
      />,
    );
    expect(screen.getByText("Sources (1)")).toBeInTheDocument();
    expect(screen.getByText("approval card")).toBeInTheDocument();
  });
});

describe("sources from the company overview", () => {
  const record = {
    n: 1,
    title: "Invoice 2026/114",
    url: "https://erp.example.com/114",
    kind: "record",
    system: "Bookkeeping",
  };
  const answer = (id: string, items: unknown[], content = "Not paid yet [1].") => (
    <AssistantTurn
      sessionId="s"
      turn={{
        kind: "assistant",
        key: id,
        replyToId: "u1",
        variants: [{ ...base, id, content, parts: [{ type: "sources", items }] }],
        liveRunId: null,
      }}
    />
  );

  it("name the system, and link to the record in a new tab", () => {
    wrap(answer("a1", [record]));
    const link = screen.getByRole("link", { name: "Invoice 2026/114 (opens in a new tab)" });
    expect(link).toHaveAttribute("href", "https://erp.example.com/114");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link.getAttribute("rel")).toContain("noopener");
    expect(screen.getByText("Bookkeeping")).toBeInTheDocument();
  });

  it.each([null, undefined, "", "javascript:alert(1)"])(
    "are system and record as text where the address is %s",
    (url) => {
      wrap(answer("a1", [{ ...record, url }]));
      expect(screen.queryByRole("link")).toBeNull();
      expect(screen.getByText("Invoice 2026/114")).toBeInTheDocument();
      expect(screen.getByText("Bookkeeping")).toBeInTheDocument();
    },
  );

  it("are where the number leads, in its own answer and not in the one before", () => {
    Element.prototype.scrollIntoView = vi.fn();
    wrap(
      <>
        {answer("a1", [{ ...record, title: "Older" }])}
        {answer("a2", [record])}
      </>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Source 1: Invoice 2026/114" }));
    expect(document.activeElement).toHaveTextContent("Invoice 2026/114");
    expect(document.activeElement?.tagName).toBe("LI");
  });

  const drawing = (
    renderedComponents: { componentKey: string; props: object }[],
    items: unknown[] = [record],
  ) => (
    <AssistantTurn
      sessionId="s"
      turn={{
        kind: "assistant",
        key: "a1",
        replyToId: "u1",
        variants: [
          {
            ...base,
            id: "a1",
            content: "Here they are.",
            renderedComponents: renderedComponents as never,
            parts: [{ type: "sources", items }],
          },
        ],
        liveRunId: null,
      }}
    />
  );
  const columns = [{ key: "a", label: "Offer", format: "currency" }];

  it.each([
    ["data_table", { columns, rows: [{ a: "1200 [1]" }] }],
    ["data_table", { columns, rows: [{ a: "x" }], caption: "By the books [1]" }],
    ["record_card", { title: "Offer", fields: [{ label: "Paid", value: "no [1]" }] }],
    ["key_value", { items: [{ label: "Paid", value: "no [1]" }] }],
    ["checklist", { items: [{ text: "Paid [1]" }] }],
    ["checklist", { items: [{ text: "Paid", note: "no [1]" }] }],
    ["timeline", { events: [{ date: "today", title: "Paid [1]" }] }],
    ["timeline", { events: [{ date: "today", title: "Paid", detail: "no [1]" }] }],
    ["stat_tiles", { tiles: [{ label: "Paid", value: "900 [1]" }] }],
    ["stat_tiles", { tiles: [{ label: "Paid", value: "900", hint: "of 1200 [1]" }] }],
    ["stat_tiles", { tiles: [{ label: "Paid", value: "900", delta: "+3 % [1]" }] }],
    ["comparison", { options: [{ name: "A", pros: ["Cheap [1]"] }, { name: "B" }] }],
    ["comparison", { options: [{ name: "A", cons: ["Late [1]"] }, { name: "B" }] }],
    ["comparison", { options: [{ name: "A", summary: "Cheap [1]" }, { name: "B" }] }],
    ["comparison", { options: [{ name: "A [1]" }, { name: "B" }] }],
    ["status_cards", { cards: [{ title: "Paid [1]" }] }],
    ["status_cards", { cards: [{ title: "Paid", subtitle: "late [1]" }] }],
    ["status_cards", { cards: [{ title: "Paid", items: [{ title: "Bill [1]" }] }] }],
    ["status_cards", { cards: [{ title: "Paid", items: [{ title: "A", subtitle: "B [1]" }] }] }],
    ["steps_flow", { steps: [{ title: "Paid [1]" }] }],
    ["steps_flow", { steps: [{ title: "Paid", detail: "late [1]" }] }],
    ["steps_flow", { steps: [{ title: "A" }], branches: [{ title: "B [1]" }] }],
    ["steps_flow", { steps: [{ title: "A" }], branches: [{ title: "B", detail: "C [1]" }] }],
    ["quote", { text: "We pay on Friday [1]" }],
    ["quote", { text: "We pay on Friday", source: "Solar21 [1]" }],
    ["data_table", { title: "Offers [1]", columns, rows: [] }],
    ["key_value", { title: "Offers [1]", items: [{ label: "a", value: "b" }] }],
    ["key_value", { groups: [{ title: "Offers [1]", items: [{ label: "a", value: "b" }] }] }],
    ["checklist", { title: "Offers [1]", items: [{ text: "a" }] }],
    ["record_card", { title: "Offer [1]", fields: [] }],
    ["record_card", { title: "Offer", subtitle: "open [1]", fields: [] }],
    ["bar_chart", { title: "Offers [1]", labels: ["a"], series: [{ name: "s", values: [1] }] }],
    ["progress_bars", { title: "Offers [1]", rows: [{ label: "a", value: 1 }] }],
    ["document", { title: "Offers [1]", body: "None." }],
    ["cards_grid", { cards: [{ title: "Offer [1]" }] }],
    ["cards_grid", { cards: [{ title: "Offer", subtitle: "open [1]" }] }],
    ["callout", { body: "Not paid [1]." }],
    [
      "tabs",
      {
        sections: [
          {
            title: "A",
            component: { component_key: "data_table", props: { columns, rows: [{ a: "[1]" }] } },
          },
        ],
      },
    ],
  ])("are cited from a %s as from the text (%#)", (componentKey, props) => {
    Element.prototype.scrollIntoView = vi.fn();
    wrap(drawing([{ componentKey, props }]));
    fireEvent.click(screen.getByRole("button", { name: "Source 1: Invoice 2026/114" }));
    expect(document.activeElement).toHaveTextContent("Invoice 2026/114");
    expect(document.activeElement?.tagName).toBe("LI");
  });

  it("leave a component's other numbers and its code as they are", () => {
    const rows = [{ a: "None [2]" }, { a: "`x[1]`" }];
    wrap(
      drawing([
        { componentKey: "data_table", props: { columns, rows } },
        { componentKey: "code", props: { code: "rows[1]" } },
      ]),
    );
    expect(screen.queryByRole("button", { name: /^Source / })).toBeNull();
    expect(screen.getByRole("cell", { name: "None [2]" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "`x[1]`" })).toBeInTheDocument();
  });

  it("leave a cited amount an amount, also when sorting", () => {
    const rows = [{ a: "1.200,50 [1]" }, { a: "300,5 [12]" }, { a: "900 [12]" }];
    const items = [record, { ...record, n: 12, title: "Ticket 9" }];
    wrap(drawing([{ componentKey: "data_table", props: { columns, rows } }], items));
    fireEvent.click(screen.getByRole("button", { name: "Offer" }));
    expect(screen.getAllByRole("cell").map((cell) => cell.textContent)).toEqual([
      "300.50[12]",
      "900.00[12]",
      "1,200.50[1]",
    ]);
  });

  describe("and links the model wrote into a component", () => {
    const url = "https://odoo.example.com/web#id=162&model=sale.order&view_type=form";
    const order = { ...record, n: 5, title: "S00162", url };
    const plain = [{ key: "a", label: "Offer" }];
    const table = (...cells: string[]) => {
      const rows = cells.map((a) => ({ a }));
      wrap(drawing([{ componentKey: "data_table", props: { columns: plain, rows } }], [order]));
      return screen.getAllByRole("cell").map((cell) => cell.textContent);
    };
    const inCells = () => screen.getAllByRole("cell").flatMap((c) => [...c.querySelectorAll("a")]);

    it("lead to the record where the address is that of a source", () => {
      expect(table(`[S00162](${url}) [5]`)).toEqual(["S00162 [5]"]);
      const [link] = inCells();
      expect(link).toHaveAttribute("href", url);
      expect(link).toHaveAttribute("target", "_blank");
      expect(link.getAttribute("rel")).toContain("noopener");
      expect(link).toHaveAccessibleName("S00162 (opens in a new tab)");
      expect(screen.getByRole("button", { name: "Source 5: S00162" })).toBeInTheDocument();
    });

    it.each([
      ["[S00162](https://evil.example.com/web#id=162) [5]", "S00162 [5]"],
      [`[S00162](${url}9)`, "S00162"],
      ["[S00162](javascript:alert(1))", "S00162"],
      ["[S00162](<https://evil.example.com/a b>)", "S00162"],
      ['[S00162](https://evil.example.com "Offer")', "S00162"],
      ["[S00162](https://evil.example.com/a_(b))", "S00162"],
    ])("are only their text for another address: %s", (cell, shown) => {
      expect(table(cell)).toEqual([shown]);
      expect(inCells()).toEqual([]);
    });

    it("lead nowhere where the address of the source itself is not for the web", () => {
      const bad = "javascript:alert(1)";
      const props = { columns: plain, rows: [{ a: `[S00162](${bad}) [5]` }] };
      wrap(drawing([{ componentKey: "data_table", props }], [{ ...order, url: bad }]));
      expect(screen.getByRole("cell")).toHaveTextContent("S00162 [5]");
      expect(inCells()).toEqual([]);
    });

    it("keep brackets in their text", () => {
      expect(table(`[Offer [5] final](${url})`, "[Offer \\[A\\]](https://a.example.com)")).toEqual([
        "Offer [5] final",
        "Offer [A]",
      ]);
      expect(inCells()).toHaveLength(1);
      expect(screen.queryByRole("button", { name: /^Source / })).toBeNull();
    });

    it("are each judged alone where a cell has two", () => {
      expect(table(`[A](${url}) [5], [B](https://b.example.com)!`)).toEqual(["A [5], B!"]);
      expect(inCells().map((link) => link.textContent)).toEqual(["A"]);
    });

    it.each([
      "https://odoo.example.com/web",
      "[S00162]",
      "[S00162] (https://a.example.com)",
      "[S00162](https://a.example.com",
      "[net](see below)",
      "[net](approx.)",
      "[Discount](net:12)",
      "`[S00162](https://a.example.com)`",
    ])("stay as they are where they are none: %s", (cell) => {
      expect(table(cell)).toEqual([cell]);
      expect(inCells()).toEqual([]);
    });

    it("are sorted by their text", () => {
      const rows = [
        { a: "[900](https://z.example.com/1)" },
        { a: "[1200](https://a.example.com/2)" },
      ];
      wrap(drawing([{ componentKey: "data_table", props: { columns, rows } }], [order]));
      fireEvent.click(screen.getByRole("button", { name: "Offer" }));
      expect(screen.getAllByRole("cell").map((cell) => cell.textContent)).toEqual([
        "900.00",
        "1,200.00",
      ]);
    });

    it.each([
      ["data_table", { columns: [{ key: "a", label: `[B](${url})` }], rows: [{ a: "x" }] }],
      ["key_value", { items: [{ label: `[B](${url})`, value: `[C](${url})` }] }],
      ["progress_bars", { rows: [{ label: `[B](${url})`, value: 1, display: `[C](${url})` }] }],
      [
        "bar_chart",
        { title: "T", labels: [`[B](${url})`], series: [{ name: `[C](${url})`, values: [1] }] },
      ],
      ["pie_chart", { title: `[A](${url})`, labels: [`[B](${url})`], values: [1] }],
      ["cards_grid", { cards: [{ title: "A", badges: [`[B](${url})`] }] }],
      ["status_cards", { cards: [{ title: "A", label: `[B](${url})` }] }],
      ["steps_flow", { title: `[A](${url})`, steps: [{ title: "x" }] }],
      ["tabs", { sections: [{ title: `[B](${url})`, body: "x" }] }],
      ["accordion", { sections: [{ title: `[B](${url})`, body: "x" }] }],
      ["tree", { root: { title: "A", badge: `[B](${url})` } }],
      ["divider", { label: `[B](${url})` }],
      ["record_card", { title: "A", fields: [{ label: `[B](${url})`, value: "x" }] }],
      ["tomorrow", { note: `[B](${url})` }],
    ])("show no address in a %s, nor to a screen reader", (componentKey, props) => {
      const { container } = wrap(drawing([{ componentKey, props }], []));
      expect(container.innerHTML).not.toContain("odoo.example.com");
    });
  });

  it("have no button for a number the model made a link of itself", () => {
    wrap(answer("a1", [record], "See [this](#cite-9)."));
    expect(screen.queryByRole("button", { name: /^Source / })).toBeNull();
    expect(screen.getByText("this")).toBeInTheDocument();
  });

  it("keep their numbers where one is missing", () => {
    wrap(answer("a1", [record, { ...record, n: 4, title: "Ticket 9" }], "A [1], B [4], C [2]."));
    expect(screen.getByRole("button", { name: "Source 4: Ticket 9" })).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /^Source / })).toHaveLength(2);
  });

  it("of a kind this app does not know, or without what they need, break no answer", () => {
    wrap(
      answer("a1", [
        { n: 1, title: "From tomorrow", url: null, kind: "hologram" },
        null,
        "x",
        { n: 2, title: { deep: 1 }, kind: "record" },
        { n: "3", title: "No number", kind: "record" },
        { n: 5, title: "Odd system", url: 7, kind: "record", system: { a: 1 } },
      ]),
    );
    expect(screen.getByText(/Not paid yet/)).toBeInTheDocument();
    expect(screen.getByText("From tomorrow")).toBeInTheDocument();
    expect(screen.getByText("Odd system")).toBeInTheDocument();
    expect(screen.getByText("Sources (2)")).toBeInTheDocument();
  });
});

describe("turn view fixes", () => {
  const a1 = { ...base, id: "a1", content: "First answer" };
  const a2 = { ...base, id: "a2", content: "Second answer" };

  it("follows a new answer after Regenerate even when paged to an older one", async () => {
    const { rerender } = wrap(
      <AssistantTurn
        sessionId="s"
        turn={{ kind: "assistant", key: "k", replyToId: "u1", variants: [a1, a2], liveRunId: null }}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /Previous answer/ }));
    expect(screen.getByText("1/2")).toBeInTheDocument();
    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <AssistantTurn
          sessionId="s"
          turn={{
            kind: "assistant",
            key: "k",
            replyToId: "u1",
            variants: [a1, a2],
            liveRunId: "r2",
          }}
          run={{
            id: "r2",
            agentId: "a",
            state: "running",
            phase: null,
            output: null,
            steps: 1,
            toolCalls: [],
            taskId: null,
            question: null,
            renderedComponents: [],
            liveAnswer: "Fresh take",
          }}
        />
      </QueryClientProvider>,
    );
    // While streaming, the newest words are their own fading span and are
    // revealed at a steady pace: match the paragraph once it is all there.
    expect(
      await screen.findByText((_, el) => el?.tagName === "P" && el.textContent === "Fresh take"),
    ).toBeInTheDocument();
  });

  it("keeps the rating per answer and resets it on a variant switch", () => {
    wrap(
      <AssistantTurn
        sessionId="s"
        turn={{ kind: "assistant", key: "k", replyToId: "u1", variants: [a1, a2], liveRunId: null }}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /Good answer/ }));
    expect(screen.getByRole("button", { name: /Good answer/ })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    fireEvent.click(screen.getByRole("button", { name: /Previous answer/ }));
    expect(screen.getByRole("button", { name: /Good answer/ })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });

  it("does not throw when the clipboard is unavailable", () => {
    const original = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
    try {
      wrap(
        <AssistantTurn
          sessionId="s"
          turn={{ kind: "assistant", key: "k", replyToId: "u1", variants: [a1], liveRunId: null }}
        />,
      );
      const errors: unknown[] = [];
      const onError = (e: ErrorEvent) => {
        errors.push(e.error);
        e.preventDefault();
      };
      window.addEventListener("error", onError);
      fireEvent.click(screen.getByRole("button", { name: /Copy answer/ }));
      window.removeEventListener("error", onError);
      expect(errors).toEqual([]);
    } finally {
      if (original) Object.defineProperty(navigator, "clipboard", original);
    }
  });

  it("gives the actions a 36px hit area", () => {
    wrap(
      <AssistantTurn
        sessionId="s"
        turn={{ kind: "assistant", key: "k", replyToId: "u1", variants: [a1], liveRunId: null }}
      />,
    );
    expect(screen.getByRole("button", { name: /Copy answer/ })).toHaveClass("size-9");
  });

  it("shows Edit and resend on touch screens with a large hit area", () => {
    const message = { ...base, id: "u1", role: "user" as const, content: "typo" };
    wrap(
      <UserTurn
        turn={{ kind: "user", key: "u1", message }}
        viewerMemberId={null}
        canEdit
        onEdit={vi.fn()}
      />,
    );
    const edit = screen.getByRole("button", { name: /Edit and resend/ });
    expect(edit).toHaveClass(
      "[@media(hover:none)]:opacity-100",
      "min-h-9",
      "[@media(pointer:coarse)]:min-h-11",
    );
  });
});

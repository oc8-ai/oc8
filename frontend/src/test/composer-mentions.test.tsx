// The composer's `@` (agent-control spec §7): a picker of agents,
// departments, skills, files and flows from the server's own search (so only
// what this member may see), keyboard-driven, ending in a mention chip that
// is sent as a structured ref.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import type { ContextItem } from "@/lib/conversation-api";

// What the server answers: the member may see one agent, one skill and one
// flow -- nothing else exists for them. The kinds asked for are recorded.
const asked = vi.hoisted(() => [] as { query: string | null; kinds?: string[] }[]);
const HITS: ContextItem[] = [
  { kind: "flow", id: "f1", label: "Onboarding" },
  { kind: "skill", id: "s1", label: "Ticket triage" },
  { kind: "agent", id: "a1", label: "Ticket OPI" },
  { kind: "knowledge_base", id: "kb1", label: "Handbook" },
];
vi.mock("@/lib/chat-commands", async (orig) => ({
  ...(await orig<typeof import("@/lib/chat-commands")>()),
  useChatModes: () => ({
    data: [
      { key: "ask", summary: "Ask", allowsTools: false, allowsWrites: false },
      { key: "plan", summary: "Plan", allowsTools: true, allowsWrites: false },
    ],
  }),
}));
vi.mock("@/lib/governance-hooks", () => ({
  useCallerCapabilities: () => null,
  useCan: () => () => true,
}));
vi.mock("@/lib/conversation-api", async (orig) => ({
  ...(await orig<typeof import("@/lib/conversation-api")>()),
  useContextSearch: (query: string | null, kinds?: string[]) => {
    asked.push({ query, kinds });
    if (query === null) return [];
    return HITS.filter(
      (h) =>
        (!kinds || kinds.includes(h.kind)) && h.label.toLowerCase().includes(query.toLowerCase()),
    );
  },
  useSessionModels: () => ({ data: [] }),
  useSetSessionModel: () => ({ mutate: vi.fn() }),
}));

import { Composer, MENTION_KINDS, type ComposerProps } from "@/components/conversation/composer";

function Harness(props: Partial<ComposerProps>) {
  const [draft, setDraft] = useState("");
  return (
    <QueryClientProvider client={new QueryClient()}>
      <Composer
        sessionId="s"
        ensureSession={async () => "s"}
        draft={draft}
        onDraftChange={setDraft}
        busy={false}
        onSend={vi.fn()}
        onStop={vi.fn()}
        modelValue={null}
        showModelPicker={false}
        {...props}
      />
    </QueryClientProvider>
  );
}

function type(box: HTMLTextAreaElement, value: string) {
  fireEvent.change(box, { target: { value, selectionStart: value.length } });
}

describe("@ in the composer", () => {
  it("asks the server for agents, departments, skills, files and flows only", () => {
    render(<Harness />);
    const box = screen.getByRole("textbox", { name: /Message/ }) as HTMLTextAreaElement;
    type(box, "ask @");
    expect(MENTION_KINDS).toEqual(["agent", "department", "skill", "file", "flow"]);
    expect(asked.some((a) => a.query === "" && a.kinds === MENTION_KINDS)).toBe(true);
    const list = screen.getByRole("listbox", { name: "Point at" });
    // Grouped in the fixed order, under headings; a knowledge base is `#`'s.
    expect(
      within(list)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["Ticket OPI", "Ticket triage", "Onboarding"]);
    expect(within(list).getByText("Agents")).toBeInTheDocument();
    expect(within(list).getByText("Skills")).toBeInTheDocument();
    expect(within(list).getByText("Flows")).toBeInTheDocument();
    expect(within(list).queryByText("Handbook")).toBeNull();
  });

  it("moves with the arrow keys, picks with Enter and sends the chip as a ref", () => {
    const onSend = vi.fn();
    render(<Harness onSend={onSend} />);
    const box = screen.getByRole("textbox", { name: /Message/ }) as HTMLTextAreaElement;
    type(box, "@ti");
    expect(screen.getByRole("option", { name: "Ticket OPI" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    fireEvent.keyDown(box, { key: "ArrowDown" });
    expect(screen.getByRole("option", { name: "Ticket triage" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    fireEvent.keyDown(box, { key: "ArrowUp" });
    fireEvent.keyDown(box, { key: "ArrowUp" });
    // Wraps to the last row.
    expect(screen.getByRole("option", { name: "Ticket triage" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    fireEvent.keyDown(box, { key: "Enter" });
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(box.value).toBe("");
    const chip = screen.getByText("@Ticket triage").closest("li") as HTMLElement;
    expect(chip).toHaveAttribute("data-mention");
    type(box, "use it for the backlog");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSend).toHaveBeenCalledWith({
      text: "use it for the backlog",
      attachmentIds: [],
      contextRefs: [{ kind: "skill", id: "s1", label: "Ticket triage", mention: true }],
    });
  });

  it("closes on Escape without picking, and a picked item is not offered twice", () => {
    render(<Harness />);
    const box = screen.getByRole("textbox", { name: /Message/ }) as HTMLTextAreaElement;
    type(box, "@onb");
    fireEvent.keyDown(box, { key: "Escape" });
    expect(screen.queryByRole("listbox")).toBeNull();
    type(box, "@onbo");
    fireEvent.keyDown(box, { key: "Enter" });
    type(box, "@onbo");
    expect(screen.getByRole("listbox")).toHaveTextContent("Nothing matches that.");
  });

  it("is off while answering a question as text only", () => {
    render(<Harness textOnlyHint="text only" />);
    const box = screen.getByRole("textbox", { name: /Message/ }) as HTMLTextAreaElement;
    type(box, "@ti");
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("offers the dock's 'Chat directly' beside an agent it may address", () => {
    const onAddressAgent = vi.fn();
    render(
      <Harness agentItems={[{ id: "a1", label: "Ticket OPI" }]} onAddressAgent={onAddressAgent} />,
    );
    const box = screen.getByRole("textbox", { name: /Message/ }) as HTMLTextAreaElement;
    type(box, "@ti");
    const direct = screen.getAllByRole("button", { name: "Chat directly" });
    expect(direct).toHaveLength(1);
    expect(direct[0]).toHaveClass("min-h-8");
    expect(
      screen.getByRole("option", { name: /direkt damit chatten|chat with it directly/ }),
    ).toBeInTheDocument();
    fireEvent.click(direct[0]);
    expect(onAddressAgent).toHaveBeenCalledWith("a1");
    expect(box.value).toBe("");
  });

  it("chats directly from the keyboard: → or Shift+Enter on the agent row", () => {
    const onAddressAgent = vi.fn();
    render(
      <Harness agentItems={[{ id: "a1", label: "Ticket OPI" }]} onAddressAgent={onAddressAgent} />,
    );
    const box = screen.getByRole("textbox", { name: /Message/ }) as HTMLTextAreaElement;
    type(box, "@ti");
    // A row without the action: → is just the caret.
    fireEvent.keyDown(box, { key: "ArrowDown" });
    fireEvent.keyDown(box, { key: "ArrowRight" });
    expect(onAddressAgent).not.toHaveBeenCalled();
    fireEvent.keyDown(box, { key: "ArrowUp" });
    fireEvent.keyDown(box, { key: "ArrowRight" });
    expect(onAddressAgent).toHaveBeenCalledWith("a1");
    onAddressAgent.mockClear();
    type(box, "@ti");
    fireEvent.keyDown(box, { key: "Enter", shiftKey: true });
    expect(onAddressAgent).toHaveBeenCalledWith("a1");
  });
});

describe("/ in the composer", () => {
  it("lists the commands only at position 0, each with a one-line explanation", () => {
    render(<Harness />);
    const box = screen.getByRole("textbox", { name: /Message/ }) as HTMLTextAreaElement;
    type(box, "/");
    const list = screen.getByRole("listbox", { name: "Commands" });
    const ask = within(list).getByRole("option", { name: /\/ask/ });
    expect(ask).toHaveTextContent("Answer from what you already know");
    expect(within(list).getByRole("option", { name: /\/plan/ })).toHaveTextContent(
      "Work out the steps",
    );
    type(box, "and/or");
    expect(screen.queryByRole("listbox")).toBeNull();
  });
});

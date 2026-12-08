import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const upload = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  uploadChatAttachment: upload,
}));
vi.mock("@/lib/chat-commands", async (orig) => ({
  ...(await orig<typeof import("@/lib/chat-commands")>()),
  useChatModes: () => ({
    data: [{ key: "plan", summary: "Plan", allowsTools: true, allowsWrites: false }],
  }),
}));
vi.mock("@/lib/governance-hooks", () => ({
  useCallerCapabilities: () => null,
  useCan: () => () => true,
}));
vi.mock("@/lib/conversation-api", async (orig) => ({
  ...(await orig<typeof import("@/lib/conversation-api")>()),
  useContextSearch: () => [{ kind: "knowledge_base", id: "kb1", label: "Handbook" }],
  // A model that reasons, so the effort chip shows too.
  useSessionModels: () => ({
    data: [
      {
        id: null,
        label: "Auto",
        provider: "",
        locality: "",
        isDefault: false,
        supportsReasoning: true,
      },
    ],
    isLoading: false,
  }),
  useSetSessionModel: () => ({ mutate: vi.fn() }),
  useSetSessionEffort: () => ({ mutate: vi.fn() }),
}));

import { Composer, type ComposerProps } from "@/components/conversation/composer";

function Harness({ draftValue = "", ...props }: Partial<ComposerProps> & { draftValue?: string }) {
  const [draft, setDraft] = useState(draftValue);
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

// On a phone the composer is one calm line until it is used (focus, a draft,
// an attachment); desktop shows everything, always.
const originalWidth = window.innerWidth;
function setWidth(px: number) {
  Object.defineProperty(window, "innerWidth", { configurable: true, value: px });
}

const web = { on: true, onChange: vi.fn() };
const plus = () => screen.queryByRole("button", { name: /Add files or context/ });
const model = () => screen.queryByRole("button", { name: /^Model:/ });
const effort = () => screen.queryByRole("button", { name: /^Reasoning:/ });
const webButton = () => screen.queryByRole("button", { name: /Web/ });
const box = () => screen.getByRole("textbox", { name: "Message" });
const settle = () => act(() => void vi.advanceTimersByTime(50));

function expectControls(shown: boolean) {
  for (const control of [plus(), model(), effort(), webButton()]) {
    if (shown) expect(control).toBeInTheDocument();
    else expect(control).not.toBeInTheDocument();
  }
}

beforeEach(() => {
  vi.useFakeTimers();
});
afterEach(() => {
  vi.useRealTimers();
  setWidth(originalWidth);
});

describe("Composer on a phone", () => {
  beforeEach(() => setWidth(390));

  it("is one line: no plus, model, effort or Web; the send slot stays", () => {
    render(<Harness showModelPicker web={web} />);
    expectControls(false);
    expect(screen.getByRole("button", { name: /^Send$/ })).toBeInTheDocument();
    expect(box()).toBeInTheDocument();
  });

  it("expands on focus and shows today's controls", () => {
    render(<Harness showModelPicker web={web} />);
    fireEvent.focus(box());
    expectControls(true);
  });

  it("expands when the idle line is tapped anywhere, and focuses the field", () => {
    render(<Harness showModelPicker web={web} />);
    const card = box().parentElement!;
    fireEvent.click(card);
    expect(document.activeElement).toBe(box());
    fireEvent.focus(box());
    expectControls(true);
  });

  it("collapses again when focus leaves with an empty draft", () => {
    render(<Harness showModelPicker web={web} />);
    fireEvent.focus(box());
    fireEvent.blur(box());
    settle();
    expectControls(false);
  });

  it("stays expanded when focus leaves while there is text", () => {
    render(<Harness showModelPicker web={web} draftValue="hello" />);
    fireEvent.focus(box());
    fireEvent.blur(box());
    settle();
    expectControls(true);
  });

  it("stays expanded while a control inside it is pressed (the keyboard may drop)", () => {
    render(<Harness showModelPicker web={web} />);
    fireEvent.focus(box());
    // iOS: a tap on a button blurs the field and focuses nothing.
    fireEvent.pointerDown(model()!);
    fireEvent.blur(box());
    settle();
    expectControls(true);
  });

  it("stays expanded when focus moves to a control inside it", () => {
    render(<Harness showModelPicker web={web} />);
    fireEvent.focus(box());
    fireEvent.blur(box(), { relatedTarget: webButton() });
    fireEvent.focus(webButton()!);
    settle();
    expectControls(true);
  });

  it("stays expanded when focus moves on into an opened menu", () => {
    render(<Harness showModelPicker web={web} />);
    fireEvent.focus(box());
    fireEvent.click(model()!);
    // Without a press first (keyboard): blur, then the menu takes focus.
    fireEvent.blur(box());
    const item = screen.getAllByRole("radio")[0];
    fireEvent.focus(item);
    settle();
    expectControls(true);
  });

  it("collapses after a press outside, where nothing takes focus", () => {
    render(<Harness showModelPicker web={web} />);
    fireEvent.focus(box());
    expectControls(true);
    fireEvent.pointerDown(document.body);
    settle();
    expectControls(false);
  });

  it("stays expanded on a press outside while the field keeps focus (scroll, iOS tap)", () => {
    render(<Harness showModelPicker web={web} />);
    box().focus();
    fireEvent.focus(box());
    fireEvent.pointerDown(document.body);
    settle();
    expectControls(true);
  });

  it("expands again on a click on the field when it is focused but folded", () => {
    render(<Harness showModelPicker web={web} />);
    box().focus(); // no synthetic focus event: the state never saw it
    expectControls(false);
    fireEvent.click(box());
    expectControls(true);
  });

  it("is expanded while a file waits to be sent", async () => {
    upload.mockResolvedValue({ id: "f1", filename: "a.pdf" });
    render(<Harness showModelPicker web={web} />);
    const file = new File(["x"], "a.pdf", { type: "application/pdf" });
    const input = document.querySelector('input[type="file"]')!;
    await act(async () => {
      fireEvent.change(input, { target: { files: [file] } });
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(screen.getByText("a.pdf")).toBeInTheDocument();
    expectControls(true);
  });

  it("keeps every control one focus away", () => {
    render(<Harness showModelPicker web={web} />);
    expect(webButton()).not.toBeInTheDocument();
    fireEvent.focus(box());
    expect(webButton()).toBeInTheDocument();
  });
});

describe("Composer on desktop", () => {
  beforeEach(() => setWidth(1280));

  it("always shows everything, focused or not", () => {
    render(<Harness showModelPicker web={web} />);
    expectControls(true);
    fireEvent.focus(box());
    fireEvent.blur(box());
    settle();
    expectControls(true);
  });
});

// Phones get 44 px touch targets on every composer control (spec 5.7); from
// sm up the pointer-sized 36 px stay.
const TOUCH = /(^|\s)(size-11|h-11)(\s|$)/;
const POINTER = /(^|\s)sm:(size-9|h-9)(\s|$)/;

describe("Composer touch targets", () => {
  beforeEach(() => setWidth(390));

  it("gives every control in the bottom row a 44 px touch target", () => {
    render(<Harness showModelPicker web={{ on: false, onChange: vi.fn() }} />);
    fireEvent.focus(box());
    const controls = [
      screen.getByRole("button", { name: /Add files or context/ }),
      screen.getByRole("button", { name: /^Model:/ }),
      screen.getByRole("button", { name: /^Reasoning:/ }),
      screen.getByRole("button", { name: /Web/ }),
      screen.getByRole("button", { name: /^Send$/ }),
    ];
    for (const control of controls) {
      expect(control.className, control.getAttribute("aria-label") ?? "").toMatch(TOUCH);
      expect(control.className, control.getAttribute("aria-label") ?? "").toMatch(POINTER);
    }
  });
});

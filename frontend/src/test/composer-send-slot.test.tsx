// The composer's send/stop slot: one fixed-size box, so what is in it changes
// without moving the buttons before it.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

vi.mock("@/lib/chat-commands", async (orig) => ({
  ...(await orig<typeof import("@/lib/chat-commands")>()),
  useChatModes: () => ({ data: [] }),
}));
vi.mock("@/lib/governance-hooks", () => ({
  useCallerCapabilities: () => null,
  useCan: () => () => true,
}));

import { Composer, type ComposerProps } from "@/components/conversation/composer";
import { sendSlotControl, type SendSlotState } from "@/components/conversation/composer-send-slot";

const base: SendSlotState = {
  busy: false,
  disabled: false,
  canSend: false,
  canQueue: false,
  sendWhileBusy: false,
};
const slot = (over: Partial<SendSlotState>) => sendSlotControl({ ...base, ...over });

describe("sendSlotControl", () => {
  it("is the plain send while idle, typed or not", () => {
    expect(slot({})).toBe("send");
    expect(slot({ canSend: true })).toBe("send");
  });

  it("is Stop while an answer runs and nothing can be sent", () => {
    expect(slot({ busy: true })).toBe("stop");
    expect(slot({ busy: true, canQueue: true, sendWhileBusy: true })).toBe("stop");
  });

  it("with text typed: the menu whenever a send applies, so Stop stays reachable", () => {
    const typed = { busy: true, canSend: true };
    expect(slot({ ...typed, canQueue: true, sendWhileBusy: true })).toBe("menu");
    expect(slot({ ...typed, canQueue: true })).toBe("menu");
    expect(slot({ ...typed, sendWhileBusy: true })).toBe("menu");
    // A running answer that takes no message: Stop stays.
    expect(slot(typed)).toBe("stop");
  });

  it("offers no Stop in a read-only chat", () => {
    expect(slot({ busy: true, disabled: true })).toBe("none");
    expect(slot({ busy: true, disabled: true, sendWhileBusy: true })).toBe("send");
  });
});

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

describe("Composer send slot", () => {
  it("keeps one slot of the same size, whatever it shows", () => {
    const { rerender } = render(<Harness />);
    const sized = (el: HTMLElement) => el.className.match(/\bsize-11\b.*\bsm:size-9\b/);
    expect(sized(screen.getByTestId("composer-send-slot"))).toBeTruthy();
    rerender(<Harness busy onSendAfter={vi.fn()} sendWhileBusy />);
    expect(screen.getAllByTestId("composer-send-slot")).toHaveLength(1);
    expect(sized(screen.getByTestId("composer-send-slot"))).toBeTruthy();
  });

  it("hides what the slot does not show from taps, focus and the accessibility tree", () => {
    render(<Harness busy />);
    const slotBox = screen.getByTestId("composer-send-slot");
    const layers = Array.from(slotBox.children) as HTMLElement[];
    const hidden = layers.filter((l) => l.getAttribute("aria-hidden") === "true");
    // Stop is the shown layer; the send and the menu are out.
    expect(hidden).toHaveLength(2);
    for (const layer of hidden) expect(layer).toHaveAttribute("inert");
    expect(screen.getByRole("button", { name: "Stop the answer" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Send" })).toBeNull();
  });

  it("opens the menu from the keyboard, picks with Enter and closes with Esc", () => {
    const onSend = vi.fn();
    const onStop = vi.fn();
    render(<Harness busy sendWhileBusy onSendAfter={onSend} onStop={onStop} draft="more" />);
    const trigger = screen.getByRole("button", { name: "Send while it answers" });
    expect(trigger).toHaveAttribute("aria-haspopup", "menu");
    fireEvent.click(trigger);
    const menu = screen.getByRole("menu");
    const items = screen.getAllByRole("menuitem");
    expect(items.map((i) => i.textContent)).toEqual([
      expect.stringContaining("Steer now"),
      expect.stringContaining("Send after"),
      expect.stringContaining("Stop the answer"),
    ]);
    fireEvent.keyDown(menu, { key: "ArrowDown" });
    fireEvent.keyDown(menu, { key: "ArrowDown" });
    fireEvent.keyDown(menu, { key: "Enter" });
    expect(onStop).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("menu")).toBeNull();

    fireEvent.click(trigger);
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    expect(screen.queryByRole("menu")).toBeNull();
    expect(trigger).toHaveFocus();
  });

  it.each([
    ["plain steer", { sendWhileBusy: true }, ["Send", "Stop the answer"]],
    ["send after only", { onSendAfter: vi.fn() }, ["Send after", "Stop the answer"]],
  ] as const)("%s with a draft: a menu with Stop that stops", (_name, props, labels) => {
    const onStop = vi.fn();
    render(<Harness busy draft="more" onStop={onStop} {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "Send while it answers" }));
    const items = screen.getAllByRole("menuitem");
    expect(items.map((i) => i.textContent)).toEqual(labels.map((l) => expect.stringContaining(l)));
    fireEvent.click(screen.getByRole("menuitem", { name: "Stop the answer" }));
    expect(onStop).toHaveBeenCalledTimes(1);
  });

  it("closes the menu when its layer goes inert, and does not reopen it later", () => {
    const props = { sendWhileBusy: true, onSendAfter: vi.fn() };
    const { rerender } = render(<Harness busy draft="more" {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "Send while it answers" }));
    expect(screen.getByRole("menu")).toBeInTheDocument();
    screen.getAllByRole("menuitem")[0].focus();
    // The draft is cleared: Stop takes the slot.
    rerender(<Harness busy draft="" {...props} />);
    expect(screen.queryByRole("menu")).toBeNull();
    expect(screen.getByRole("textbox", { name: /Message/ })).toHaveFocus();
    // Typing again shows the menu icon closed.
    rerender(<Harness busy draft="again" {...props} />);
    expect(screen.queryByRole("menu")).toBeNull();
    expect(screen.getByRole("button", { name: "Send while it answers" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  });
});

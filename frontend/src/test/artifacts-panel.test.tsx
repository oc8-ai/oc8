// An answer's artifacts as cards that open beside the chat (spec §5.2):
// Preview | Code, copy, download, versions on the message path, a sheet
// under 1024 px; previews never run in the page (§4.1).
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mermaid = vi.hoisted(() => ({
  initialize: vi.fn(),
  parse: vi.fn(async () => ({ diagramType: "flowchart" })),
  render: vi.fn(async () => ({
    svg: '<svg xmlns="http://www.w3.org/2000/svg"><text>Drawn</text></svg>',
  })),
}));
vi.mock("mermaid", () => ({ default: mermaid }));
vi.mock("shiki", () => ({
  codeToHtml: async (code: string) =>
    `<pre class="shiki"><code>${code.replace(/&/g, "&amp;").replace(/</g, "&lt;")}</code></pre>`,
}));
const previews = vi.hoisted(() => ({
  value: { data: { runScripts: true }, isError: false } as {
    data?: { runScripts: boolean };
    isError: boolean;
    dataUpdatedAt?: number;
    errorUpdatedAt?: number;
  },
}));
vi.mock("@/lib/preview-settings", () => ({ usePreviewSettings: () => previews.value }));
vi.mock("@/lib/record-links", async (orig) => ({
  ...(await orig<typeof import("@/lib/record-links")>()),
  useVerifiedLinks: () => ({ data: undefined }),
}));

import { ChatMarkdown } from "@/components/chat-markdown";
import { ArtifactPanel } from "@/components/conversation/artifacts/artifact-panel";
import {
  ArtifactsContext,
  liveArtifactsId,
  previewScripts,
  useArtifactsPanel,
  usePanelAsSheet,
} from "@/components/conversation/artifacts/context";
import { GUARD } from "@/components/conversation/artifacts/sandbox-srcdoc";
import type { TurnModel } from "@/components/conversation/types";
import type { ChatMessageDTO } from "@/lib/hooks-chat";

const page = (title: string, body: string) =>
  "```html\n<!doctype html>\n<title>" + title + "</title>\n" + body + "\n```";

function message(
  id: string,
  content: string,
  runId: string | null = null,
  restricted = false,
): ChatMessageDTO {
  return { id, content, runId, role: "assistant", restricted } as unknown as ChatMessageDTO;
}

function answer(m: ChatMessageDTO): TurnModel {
  return { kind: "assistant", key: m.id, replyToId: null, variants: [m], liveRunId: null };
}

/** The conversation's wiring, without the rest of the conversation: each
 *  turn's answer through ChatMarkdown, the live one last, and the panel. */
function Chat({
  turns,
  live,
  wide = true,
  sessionId = "s1",
}: {
  turns: TurnModel[];
  live?: { runId: string; text: string };
  wide?: boolean;
  sessionId?: string;
}) {
  const panel = useArtifactsPanel(sessionId, turns);
  const narrow = usePanelAsSheet();
  return (
    <ArtifactsContext.Provider value={panel.context}>
      {turns.map((turn) =>
        turn.kind === "assistant" ? (
          <ChatMarkdown
            key={turn.key}
            text={turn.variants[0].content}
            messageId={turn.variants[0].id}
            artifactsOf={turn.variants[0].id}
          />
        ) : null,
      )}
      {live && (
        <ChatMarkdown text={live.text} streaming artifactsOf={liveArtifactsId(live.runId)} />
      )}
      <ArtifactPanel
        artifact={panel.current}
        versions={panel.versions}
        mode={panel.mode}
        scriptsOn={panel.scriptsOn}
        onScripts={panel.setScriptsOn}
        onSelect={panel.open}
        onClose={panel.close}
        asSheet={narrow || !wide}
      />
    </ArtifactsContext.Provider>
  );
}

function stubWidth(px: number) {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: /max-width: (\d+)px/.test(query) && px <= Number(/max-width: (\d+)px/.exec(query)![1]),
    media: query,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
}

beforeEach(() => {
  stubWidth(1440);
  previews.value = { data: { runScripts: true }, isError: false };
});
afterEach(() => vi.restoreAllMocks());

describe("artifact cards", () => {
  it("shows an html block as a card and opens it in a sandboxed preview", () => {
    render(<Chat turns={[answer(message("m1", "Here:\n\n" + page("Clock", "<p>12:00</p>")))]} />);
    const card = screen.getByRole("button", { name: "Open Clock" });
    expect(card).toHaveTextContent("HTML · 3 lines");
    // The block itself is not in the answer.
    expect(screen.queryByText(/<p>12:00<\/p>/)).toBeNull();
    fireEvent.click(card);
    expect(card).toHaveAttribute("aria-pressed", "true");
    const panel = screen.getByRole("complementary", { name: "Clock" });
    const frame = within(panel).getByTitle("Clock");
    expect(frame.tagName).toBe("IFRAME");
    // Previews start without scripts; a page without any needs nothing more.
    expect(frame.getAttribute("sandbox")).toBe("");
    expect(frame.getAttribute("srcdoc")).toContain("<p>12:00</p>");
    fireEvent.click(within(panel).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("complementary")).toBeNull();
  });

  it("keeps short code inline and shows long code as a card with a Code view only", async () => {
    const short = "```js\nshort()\n```";
    const long = "```python\n# Report builder\n" + "x = 1\n".repeat(20) + "```";
    render(<Chat turns={[answer(message("m1", short + "\n\n" + long))]} />);
    expect(screen.getByText("short()")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open Report builder" }));
    const panel = screen.getByRole("complementary");
    expect(within(panel).queryByRole("tab")).toBeNull();
    // Highlighted once Shiki is there.
    await waitFor(() =>
      expect(panel.querySelector(".shiki")).toHaveTextContent("# Report builder"),
    );
  });

  it("without a conversation, an answer shows its blocks as before", () => {
    render(<ChatMarkdown text={page("Clock", "<p>12:00</p>")} artifactsOf="m1" />);
    expect(screen.queryByTestId("artifact-card")).toBeNull();
    expect(screen.getByText(/<p>12:00<\/p>/)).toBeInTheDocument();
  });
});

describe("while the answer streams", () => {
  it("says writing… and previews only once the block is closed", () => {
    const open = "Building:\n\n```html\n<title>Clock</title>\n<p>12";
    const { rerender } = render(<Chat turns={[]} live={{ runId: "r1", text: open }} />);
    const card = screen.getByRole("button", { name: "Open Clock" });
    expect(card).toHaveTextContent("writing…");
    fireEvent.click(card);
    const panel = screen.getByRole("complementary");
    expect(within(panel).getByRole("status")).toHaveTextContent("Writing…");
    expect(panel.querySelector("iframe")).toBeNull();

    rerender(<Chat turns={[]} live={{ runId: "r1", text: open + ":00</p>\n```\n\nDone." }} />);
    expect(screen.getByRole("button", { name: "Open Clock" })).toHaveTextContent("HTML");
    const frame = screen.getByTitle("Clock");
    expect(frame.getAttribute("srcdoc")).toContain("<p>12:00</p>");
  });

  it("stays open on the saved answer once it lands", () => {
    const text = page("Clock", "<p>12:00</p>");
    const { rerender } = render(<Chat turns={[]} live={{ runId: "r1", text }} />);
    fireEvent.click(screen.getByRole("button", { name: "Open Clock" }));
    rerender(<Chat turns={[answer(message("m9", text, "r1"))]} />);
    expect(screen.getByRole("complementary", { name: "Clock" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open Clock" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });
});

describe("the panel", () => {
  it("switches between Preview and Code and copies the source", async () => {
    const writeText = vi.fn(async () => undefined);
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    render(<Chat turns={[answer(message("m1", page("Clock", "<p>12:00</p>")))]} />);
    fireEvent.click(screen.getByRole("button", { name: "Open Clock" }));
    const panel = screen.getByRole("complementary");
    expect(within(panel).getByRole("tab", { name: "Preview" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    fireEvent.mouseDown(within(panel).getByRole("tab", { name: "Code" }));
    await waitFor(() => expect(panel.querySelector(".shiki")).toHaveTextContent("<p>12:00</p>"));
    expect(panel.querySelector("iframe")).toBeNull();
    await act(async () => {
      fireEvent.click(within(panel).getByRole("button", { name: "Copy" }));
    });
    expect(writeText).toHaveBeenCalledWith("<!doctype html>\n<title>Clock</title>\n<p>12:00</p>");
  });

  it("downloads the source under the title's file name", () => {
    const createObjectURL = vi.fn(() => "blob:x");
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL, revokeObjectURL: vi.fn() }));
    const clicked: HTMLAnchorElement[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      clicked.push(this);
    });
    render(<Chat turns={[answer(message("m1", page("Sales Board", "<p>x</p>")))]} />);
    fireEvent.click(screen.getByRole("button", { name: "Open Sales Board" }));
    fireEvent.click(screen.getByRole("button", { name: "Download sales-board.html" }));
    expect(clicked).toHaveLength(1);
    expect(clicked[0].download).toBe("sales-board.html");
    const blob = (createObjectURL.mock.calls[0] as unknown as [Blob])[0];
    // Bytes, never a page a browser would render in the oc8 origin.
    expect(blob.type).toBe("application/octet-stream");
  });

  it("steps through the versions with the same title on the path", () => {
    render(
      <Chat
        turns={[
          answer(message("m1", page("Clock", "<p>v1</p>"))),
          answer(message("m2", page("Other", "<p>o</p>"))),
          answer(message("m3", page("Clock", "<p>v2</p>"))),
        ]}
      />,
    );
    fireEvent.click(screen.getAllByRole("button", { name: "Open Clock" })[1]);
    const panel = screen.getByRole("complementary");
    expect(within(panel).getByText("2/2")).toBeInTheDocument();
    expect(within(panel).getByRole("button", { name: "Next version" })).toBeDisabled();
    expect(within(panel).getByTitle("Clock").getAttribute("srcdoc")).toContain("<p>v2</p>");
    fireEvent.click(within(panel).getByRole("button", { name: "Previous version" }));
    expect(within(panel).getByText("1/2")).toBeInTheDocument();
    expect(within(panel).getByTitle("Clock").getAttribute("srcdoc")).toContain("<p>v1</p>");
    // The answer's card for that version is the open one now.
    const [first, second] = screen.getAllByRole("button", { name: "Open Clock" });
    expect(first).toHaveAttribute("aria-pressed", "true");
    expect(second).toHaveAttribute("aria-pressed", "false");
  });

  it("is a sheet under 1024 px", () => {
    stubWidth(1023);
    render(<Chat turns={[answer(message("m1", page("Clock", "<p>x</p>")))]} />);
    fireEvent.click(screen.getByRole("button", { name: "Open Clock" }));
    expect(screen.queryByRole("complementary")).toBeNull();
    const sheet = screen.getByRole("dialog", { name: "Clock" });
    expect(within(sheet).getByTitle("Clock").getAttribute("sandbox")).toBe("");
  });

  it("keeps the header's actions clear of the sheet's own close button", () => {
    // At 390 px the sheet's Close (absolute, right-4) sat on top of Download.
    stubWidth(390);
    render(<Chat turns={[answer(message("m1", page("Clock", "<p>x</p>")))]} />);
    fireEvent.click(screen.getByRole("button", { name: "Open Clock" }));
    const sheet = screen.getByRole("dialog", { name: "Clock" });
    const header = within(sheet).getByRole("button", {
      name: "Download clock.html",
    }).parentElement!;
    expect(header.classList.contains("pr-12")).toBe(true);
  });

  it("needs no room for a close button it draws itself beside the chat", () => {
    render(<Chat turns={[answer(message("m1", page("Clock", "<p>x</p>")))]} />);
    fireEvent.click(screen.getByRole("button", { name: "Open Clock" }));
    const close = screen.getByRole("button", { name: "Close" });
    const header = close.parentElement!;
    expect(header.contains(screen.getByRole("button", { name: "Download clock.html" }))).toBe(true);
    expect(header.classList.contains("pr-12")).toBe(false);
  });

  it("shows SVG as an image, never inline", () => {
    const svg =
      '```svg\n<svg xmlns="http://www.w3.org/2000/svg"><title>Logo</title><script>alert(1)</script></svg>\n```';
    const { container } = render(<Chat turns={[answer(message("m1", svg))]} />);
    fireEvent.click(screen.getByRole("button", { name: "Open Logo" }));
    const img = screen.getByRole("img", { name: "Logo" });
    expect(img.getAttribute("src")).toMatch(/^data:image\/svg\+xml/);
    expect(document.querySelector("svg title")).toBeNull();
    expect(document.querySelector("script")).toBeNull();
    expect(container.querySelector("iframe")).toBeNull();
  });

  it("draws Mermaid in the page, in strict mode, as an image", async () => {
    const diagram = "```mermaid\n%% Order flow\ngraph TD; A-->B\n```";
    render(<Chat turns={[answer(message("m1", diagram))]} />);
    // The diagram stays inline in the answer and opens beside it.
    fireEvent.click(await screen.findByRole("button", { name: "Open" }));
    const panel = screen.getByRole("complementary", { name: "Order flow" });
    const img = await within(panel).findByRole("img", { name: "Diagram" });
    expect(decodeURIComponent(img.getAttribute("src")!)).toContain("<text>Drawn</text>");
    expect(mermaid.initialize).toHaveBeenCalledWith(
      expect.objectContaining({ securityLevel: "strict" }),
    );
  });

  it("moves focus into the panel, closes on Escape and gives focus back", () => {
    render(<Chat turns={[answer(message("m1", page("Clock", "<p>x</p>")))]} />);
    const card = screen.getByRole("button", { name: "Open Clock" });
    card.focus();
    fireEvent.click(card);
    const panel = screen.getByRole("complementary", { name: "Clock" });
    expect(panel).toHaveFocus();
    fireEvent.keyDown(panel, { key: "Escape" });
    expect(screen.queryByRole("complementary")).toBeNull();
    expect(card).toHaveFocus();
  });
});

describe("the card", () => {
  it("is named by its title and described by its state", () => {
    render(<Chat turns={[answer(message("m1", page("Clock", "<p>x</p>")))]} />);
    const card = screen.getByRole("button", { name: "Open Clock" });
    expect(card).toHaveAccessibleDescription("HTML · 3 lines");
    expect(card).not.toHaveAttribute("aria-label");
  });
});

/** A page with a script of its own. */
const SCRIPTED =
  '<p id="t">static</p><script>document.getElementById("t").textContent="ran"</script>';

const runButton = () => screen.queryByRole("button", { name: "Run scripts" });

describe("static previews", () => {
  const open = () => {
    fireEvent.click(screen.getByRole("button", { name: "Open Clock" }));
    return screen.getByTitle("Clock");
  };

  it("runs no script for an answer with restricted content, and says why", () => {
    render(<Chat turns={[answer(message("m1", page("Clock", SCRIPTED), null, true))]} />);
    const frame = open();
    expect(frame.getAttribute("sandbox")).toBe("");
    expect(frame.getAttribute("srcdoc")).toContain("script-src 'none'");
    expect(screen.getByRole("note")).toHaveTextContent(
      "Shown without scripts because this answer contains restricted content.",
    );
    expect(runButton()).toBeNull();
  });

  it("runs no script when an admin turned scripts off, or the setting cannot be read", () => {
    previews.value = { data: { runScripts: false }, isError: false };
    const { unmount } = render(<Chat turns={[answer(message("m1", page("Clock", SCRIPTED)))]} />);
    expect(open().getAttribute("sandbox")).toBe("");
    expect(screen.getByRole("note")).toHaveTextContent("turned off for your organization");
    expect(runButton()).toBeNull();
    unmount();
    previews.value = { data: undefined, isError: true };
    render(<Chat turns={[answer(message("m1", page("Clock", SCRIPTED)))]} />);
    expect(open().getAttribute("sandbox")).toBe("");
    expect(screen.getByRole("note")).toHaveTextContent("could not be read");
    expect(runButton()).toBeNull();
  });

  it("runs no script for a message that does not say whether it is restricted", () => {
    const old = { id: "m1", content: page("Clock", SCRIPTED), runId: null, role: "assistant" };
    render(<Chat turns={[answer(old as unknown as ChatMessageDTO)]} />);
    expect(open().getAttribute("sandbox")).toBe("");
    expect(screen.getByRole("note")).toHaveTextContent("restricted content");
    expect(runButton()).toBeNull();
  });

  it("keeps the last setting through a failed refresh, for ten minutes at most", () => {
    const minute = 60_000;
    previews.value = {
      data: { runScripts: true },
      isError: true,
      dataUpdatedAt: 0,
      errorUpdatedAt: 9 * minute,
    };
    const { unmount } = render(<Chat turns={[answer(message("m1", page("Clock", SCRIPTED)))]} />);
    expect(open().getAttribute("sandbox")).toBe("");
    fireEvent.click(runButton()!);
    expect(screen.getByTitle("Clock").getAttribute("sandbox")).toBe("allow-scripts");
    unmount();
    previews.value = { ...previews.value, errorUpdatedAt: 11 * minute };
    render(<Chat turns={[answer(message("m1", page("Clock", SCRIPTED)))]} />);
    expect(open().getAttribute("sandbox")).toBe("");
    expect(screen.getByRole("note")).toHaveTextContent("could not be read");
    expect(runButton()).toBeNull();
  });

  it("waits for the setting before showing a page", () => {
    previews.value = { data: undefined, isError: false };
    render(<Chat turns={[answer(message("m1", page("Clock", "<p>x</p>")))]} />);
    fireEvent.click(screen.getByRole("button", { name: "Open Clock" }));
    expect(screen.queryByTitle("Clock")).toBeNull();
  });

  it("runs no script in a live answer until it is saved", () => {
    const text = page("Clock", SCRIPTED);
    const { rerender } = render(<Chat turns={[]} live={{ runId: "r1", text }} />);
    expect(open().getAttribute("sandbox")).toBe("");
    expect(screen.getByRole("note")).toHaveTextContent("until the answer is saved");
    expect(runButton()).toBeNull();
    rerender(<Chat turns={[answer(message("m9", text, "r1"))]} />);
    // Saved: scripts may run now, once the person asks for them.
    expect(screen.getByTitle("Clock").getAttribute("sandbox")).toBe("");
    expect(screen.queryByRole("note")).toBeNull();
    expect(runButton()).not.toBeNull();
  });
});

describe("scripts on request", () => {
  const open = (name = "Open Clock") => {
    fireEvent.click(screen.getAllByRole("button", { name })[0]);
    return screen.getByTitle("Clock");
  };
  const firstScript = (frame: HTMLElement) =>
    new DOMParser()
      .parseFromString(frame.getAttribute("srcdoc")!, "text/html")
      .querySelector("script")?.textContent;

  it("starts a page with scripts static and says so", () => {
    render(<Chat turns={[answer(message("m1", page("Clock", SCRIPTED)))]} />);
    const frame = open();
    expect(frame.getAttribute("sandbox")).toBe("");
    expect(frame.getAttribute("srcdoc")).not.toContain(GUARD);
    expect(frame.getAttribute("srcdoc")).toContain("script-src 'none'");
    // The sentence is the live region; the button sits beside it, so a
    // toggle announces the new state once, not the button's label too.
    const said = screen.getByRole("status");
    expect(said).toHaveTextContent("Scripts in this preview are off.");
    expect(within(said).queryByRole("button")).toBeNull();
    expect(
      within(said.parentElement!).getByRole("button", { name: "Run scripts" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("note")).toBeNull();
  });

  it("runs them on a click and stops them again, keeping focus on the control", () => {
    render(<Chat turns={[answer(message("m1", page("Clock", SCRIPTED)))]} />);
    open();
    const control = runButton()!;
    control.focus();
    fireEvent.click(control);
    const frame = screen.getByTitle("Clock");
    expect(frame.getAttribute("sandbox")).toBe("allow-scripts");
    expect(firstScript(frame)).toBe(GUARD);
    expect(frame.getAttribute("srcdoc")).not.toContain("script-src 'none'");
    const stop = screen.getByRole("button", { name: "Stop scripts" });
    expect(stop).toHaveFocus();
    expect(screen.getByRole("status")).toHaveTextContent("Scripts in this preview are running.");
    fireEvent.click(stop);
    const again = screen.getByTitle("Clock");
    expect(again.getAttribute("sandbox")).toBe("");
    expect(again.getAttribute("srcdoc")).not.toContain(GUARD);
    expect(runButton()).toHaveFocus();
  });

  it("offers Run for inline handlers and javascript: URLs too", () => {
    const { unmount } = render(
      <Chat turns={[answer(message("m1", page("Clock", '<button onclick="go()">Go</button>')))]} />,
    );
    open();
    expect(runButton()).not.toBeNull();
    unmount();
    render(
      <Chat turns={[answer(message("m1", page("Clock", '<a href=" JavaScript:go()">Go</a>')))]} />,
    );
    open();
    expect(runButton()).not.toBeNull();
  });

  it("shows a page without script as it is: no bar, no button", () => {
    render(<Chat turns={[answer(message("m1", page("Clock", "<p>12:00</p>")))]} />);
    const frame = open();
    expect(frame.getAttribute("sandbox")).toBe("");
    expect(screen.queryByRole("status")).toBeNull();
    expect(runButton()).toBeNull();
  });

  it("forgets the choice on another version", () => {
    render(
      <Chat
        turns={[
          answer(message("m1", page("Clock", SCRIPTED))),
          answer(message("m2", page("Clock", SCRIPTED + "<p>v2</p>"))),
        ]}
      />,
    );
    fireEvent.click(screen.getAllByRole("button", { name: "Open Clock" })[1]);
    fireEvent.click(runButton()!);
    expect(screen.getByTitle("Clock").getAttribute("sandbox")).toBe("allow-scripts");
    fireEvent.click(screen.getByRole("button", { name: "Previous version" }));
    expect(screen.getByTitle("Clock").getAttribute("sandbox")).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Next version" }));
    expect(screen.getByTitle("Clock").getAttribute("sandbox")).toBe("");
    expect(runButton()).not.toBeNull();
  });

  it("forgets the choice in another chat", () => {
    const turns = [answer(message("m1", page("Clock", SCRIPTED)))];
    const { rerender } = render(<Chat turns={turns} sessionId="s1" />);
    open();
    fireEvent.click(runButton()!);
    expect(screen.getByTitle("Clock").getAttribute("sandbox")).toBe("allow-scripts");
    rerender(<Chat turns={turns} sessionId="s2" />);
    expect(screen.queryByTitle("Clock")).toBeNull();
    expect(open().getAttribute("sandbox")).toBe("");
    rerender(<Chat turns={turns} sessionId="s1" />);
    expect(open().getAttribute("sandbox")).toBe("");
  });

  it("goes static when an admin turns scripts off while they run, and stays so", () => {
    const turns = [answer(message("m1", page("Clock", SCRIPTED)))];
    const { rerender } = render(<Chat turns={turns} />);
    open();
    fireEvent.click(runButton()!);
    expect(screen.getByTitle("Clock").getAttribute("sandbox")).toBe("allow-scripts");
    previews.value = { data: { runScripts: false }, isError: false };
    rerender(<Chat turns={turns} />);
    expect(screen.getByTitle("Clock").getAttribute("sandbox")).toBe("");
    expect(screen.queryByRole("button", { name: /scripts/ })).toBeNull();
    expect(screen.getByRole("note")).toHaveTextContent("turned off for your organization");
    // Turned on again: the person asks again.
    previews.value = { data: { runScripts: true }, isError: false };
    rerender(<Chat turns={turns} />);
    expect(screen.getByTitle("Clock").getAttribute("sandbox")).toBe("");
    expect(runButton()).not.toBeNull();
  });

  it("keeps a page it cannot read safely static, with its note and no button", () => {
    render(<Chat turns={[answer(message("m1", page("Clock", SCRIPTED)))]} />);
    const Real = DOMParser;
    class Growing {
      parseFromString(html: string, type: DOMParserSupportedType) {
        return new Real().parseFromString(`${html}<i></i>`, type);
      }
    }
    vi.stubGlobal("DOMParser", Growing);
    try {
      const frame = open();
      expect(frame.getAttribute("sandbox")).toBe("");
      expect(screen.getByRole("note")).toHaveTextContent("could not be read safely");
      expect(runButton()).toBeNull();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("fits the bar in the sheet at 390 px", () => {
    stubWidth(390);
    render(<Chat turns={[answer(message("m1", page("Clock", SCRIPTED)))]} />);
    open();
    const sheet = screen.getByRole("dialog", { name: "Clock" });
    const bar = within(sheet).getByRole("status").parentElement!;
    // Below the header (which keeps clear of the sheet's Close), wrapping.
    const header = within(sheet).getByRole("button", {
      name: "Download clock.html",
    }).parentElement!;
    expect(header.contains(bar)).toBe(false);
    expect(bar.classList.contains("flex-wrap")).toBe(true);
  });
});

describe("previewScripts", () => {
  it("runs scripts only when they are allowed and the person asked", () => {
    expect(previewScripts("scripts", true)).toBe(true);
    expect(previewScripts("scripts", false)).toBe(false);
    for (const mode of ["restricted", "unsaved", "off", "unknown", "pending"] as const) {
      expect(previewScripts(mode, true)).toBe(false);
    }
  });
});

import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as hc from "@/lib/hooks-copilot";
import { CopilotAvatar, CopilotPersonaHeader } from "@/components/copilot-persona";

vi.mock("@/lib/api", () => ({ api: { get: vi.fn(), post: vi.fn() } }));
afterEach(() => vi.restoreAllMocks());
const wrap = (ui: React.ReactElement) =>
  render(<QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>);

describe("CopilotPersonaHeader", () => {
  it("shows name and computed status", () => {
    vi.spyOn(hc, "useCopilotProfile").mockReturnValue({
      data: {
        displayName: "Alfred",
        avatar: { shape: "star", color: "teal" },
        pausedAt: null,
        status: "working",
        activeCount: 2,
        agentId: "a",
      },
    } as never);
    wrap(<CopilotPersonaHeader variant="page" />);
    // Oscar is always Oscar: an old custom name from the API is not shown.
    expect(screen.getByText("Oscar")).toBeInTheDocument();
    expect(screen.queryByText("Alfred")).not.toBeInTheDocument();
    expect(screen.getByText("Working on 2 things")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /pause/i })).toBeInTheDocument();
  });
  it("gives the title room under 400px: the button labels are for screen readers only (E2E M)", () => {
    vi.spyOn(hc, "useCopilotProfile").mockReturnValue({
      data: {
        displayName: "Copilot",
        avatar: { shape: "round", color: "indigo" },
        pausedAt: null,
        status: "ready",
        activeCount: 0,
        agentId: "a",
      },
    } as never);
    wrap(<CopilotPersonaHeader variant="page" onOpenProfile={vi.fn()} />);
    for (const name of [/pause/i, /profile/i]) {
      const button = screen.getByRole("button", { name });
      expect(button.querySelector("span")?.className).toContain("max-[399px]:sr-only");
    }
  });
  it("names Oscar before the profile loads and offers no name or avatar edit", () => {
    vi.spyOn(hc, "useCopilotProfile").mockReturnValue({ data: undefined } as never);
    wrap(<CopilotPersonaHeader variant="page" />);
    expect(screen.getByText("Oscar")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /profile/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    // Nothing left to edit: the profile PATCH (name, avatar) is gone.
    expect("useUpdateCopilotProfile" in hc).toBe(false);
  });
  it("offers resume when paused", () => {
    vi.spyOn(hc, "useCopilotProfile").mockReturnValue({
      data: {
        displayName: "Copilot",
        avatar: { shape: "round", color: "indigo" },
        pausedAt: "x",
        status: "paused",
        activeCount: 0,
        agentId: "a",
      },
    } as never);
    wrap(<CopilotPersonaHeader variant="page" />);
    expect(screen.getByRole("button", { name: /resume/i })).toBeInTheDocument();
  });
  it("dock variant has no pause button and renders children", () => {
    vi.spyOn(hc, "useCopilotProfile").mockReturnValue({
      data: {
        displayName: "Copilot",
        avatar: { shape: "drop", color: "rose" },
        pausedAt: null,
        status: "ready",
        activeCount: 0,
        agentId: "a",
      },
    } as never);
    wrap(
      <CopilotPersonaHeader variant="dock">
        <span>child-slot</span>
      </CopilotPersonaHeader>,
    );
    expect(screen.queryByRole("button", { name: /pause/i })).not.toBeInTheDocument();
    expect(screen.getByText("child-slot")).toBeInTheDocument();
    expect(screen.getByText("Ready")).toBeInTheDocument();
  });
});

describe("CopilotAvatar", () => {
  it("is the oc8 octopus at the given size, hidden from assistive tech", () => {
    const { container } = render(<CopilotAvatar state="idle" size={40} />);
    const img = container.querySelector("img")!;
    expect(img).toHaveAttribute("src", "/octopus_oc8.svg");
    expect(img).toHaveAttribute("alt", "");
    expect(img).toHaveAttribute("aria-hidden", "true");
    expect(img).toHaveAttribute("draggable", "false");
    expect(img).toHaveAttribute("width", "40");
    expect(img).toHaveAttribute("height", "40");
    expect(img.className).toContain("select-none");
    expect(container.querySelector("svg circle")).toBeNull();
  });
  it("shows the working, paused and waiting states", () => {
    const { container, rerender } = render(<CopilotAvatar state="working" />);
    const root = () => container.querySelector("[data-avatar-state]")!;
    expect(root().className).toContain("octopus-breathe");
    rerender(<CopilotAvatar state="paused" />);
    expect(root().className).not.toContain("octopus-breathe");
    expect(root().className).toContain("opacity-50");
    expect(root().className).toContain("grayscale");
    expect(screen.queryByTestId("avatar-waiting-dot")).not.toBeInTheDocument();
    rerender(<CopilotAvatar state="waiting" />);
    expect(screen.getByTestId("avatar-waiting-dot")).toBeInTheDocument();
    expect(root()).toHaveAttribute("data-avatar-state", "waiting");
  });
});

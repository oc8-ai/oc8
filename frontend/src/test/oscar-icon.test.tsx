import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import { OscarNavIcon } from "@/components/app-shell";
import { AgentAvatar } from "@/components/agent-avatar";
import { OscarIcon } from "@/components/copilot-persona";
import { TriggerLine } from "@/components/conversation/live-timeline";
import { MobileTabBar } from "@/components/mobile-tab-bar";
import type { LiveRunDTO } from "@/lib/conversation-api";

vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ children, to, ...rest }: { children: ReactNode; to: string }) => (
    <a href={to} {...rest}>
      {children}
    </a>
  ),
  useRouterState: () => "/oscar",
}));

vi.mock("@/lib/mobile-shell", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/mobile-shell")>()),
  useMobileTabBarVisible: () => true,
}));

const { profileMock } = vi.hoisted(() => ({ profileMock: vi.fn() }));
vi.mock("@/lib/governance-hooks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/governance-hooks")>()),
  useCan: () => () => true,
}));
vi.mock("@/lib/hooks-copilot", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/hooks-copilot")>()),
  useCopilotProfile: () => ({ data: profileMock() }),
}));

const OCTOPUS = 'img[src="/octopus_oc8.svg"]';

function withClient(ui: ReactNode, assistantId?: string) {
  const qc = new QueryClient();
  if (assistantId) qc.setQueryData(["assistant"], { agentId: assistantId });
  return <QueryClientProvider client={qc}>{ui}</QueryClientProvider>;
}

describe("Oscar is always the octopus", () => {
  it("the mobile tab bar's Oscar tab shows the octopus", () => {
    const { container } = render(<MobileTabBar workCount={0} showsCopilot showsRuns={false} />);
    expect(container.querySelector(`a[href="/oscar"] ${OCTOPUS}`)).not.toBeNull();
  });

  it("OscarIcon is the octopus", () => {
    const { container } = render(<OscarIcon className="h-4 w-4" />);
    expect(container.querySelector(OCTOPUS)).not.toBeNull();
  });

  it("a delegation handed over by Oscar shows the octopus and keeps its words", () => {
    const run = {
      id: "r",
      state: "completed",
      source: "delegation",
      trigger: { kind: "delegation", label: "Oscar", delegatorIsAssistant: true },
      startedBy: null,
    } as unknown as LiveRunDTO;
    const { container, getByText } = render(<TriggerLine run={run} />);
    expect(container.querySelector(OCTOPUS)).not.toBeNull();
    expect(getByText("Delegated by Oscar")).toBeInTheDocument();
  });

  it("another agent's delegation, or an event on an oc8/copilot source, shows no octopus", () => {
    const delegated = {
      id: "r",
      state: "completed",
      source: "delegation",
      trigger: { kind: "delegation", label: "Rex" },
      startedBy: null,
    } as unknown as LiveRunDTO;
    const event = {
      id: "r2",
      state: "completed",
      source: "event",
      trigger: { kind: "event", label: "oc8/copilot/member-1" },
      startedBy: null,
    } as unknown as LiveRunDTO;
    for (const run of [delegated, event]) {
      const { container, unmount } = render(<TriggerLine run={run} />);
      expect(container.querySelector(OCTOPUS)).toBeNull();
      unmount();
    }
  });

  it("the sidebar's Oscar icon is one octopus and is greyed while paused", () => {
    profileMock.mockReturnValue({ status: "paused" });
    const { container } = render(<OscarNavIcon />);
    expect(container.querySelectorAll(OCTOPUS)).toHaveLength(1);
    expect(container.querySelector('[data-avatar-state="paused"]')).toHaveClass("grayscale");
  });

  it("an avatar for the tenant assistant is the octopus, any other agent's is not", () => {
    const oscar = render(withClient(<AgentAvatar seed="asst-1" size={32} />, "asst-1"));
    expect(oscar.container.querySelector(OCTOPUS)).not.toBeNull();
    oscar.unmount();
    const other = render(withClient(<AgentAvatar seed="agent-2" size={32} />, "asst-1"));
    expect(other.container.querySelector(OCTOPUS)).toBeNull();
  });

  it("without a cached assistant no avatar is the octopus", () => {
    const { container } = render(withClient(<AgentAvatar seed="asst-1" size={32} />));
    expect(container.querySelector(OCTOPUS)).toBeNull();
  });
});

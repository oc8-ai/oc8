import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { CopilotSkillsSetting } from "@/components/settings/copilot-skills-setting";
import type { CopilotSkillDTO } from "@/lib/hooks";

// An admin switches the organisation's skills on and off for the Copilot.

const { get, put, may } = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), may: vi.fn() }));

vi.mock("@/lib/api", () => ({
  api: { get: (path: string) => get(path), put: (path: string, body: unknown) => put(path, body) },
}));
vi.mock("@/lib/governance-hooks", () => ({ useMay: () => may }));
vi.mock("@tanstack/react-router", () => ({
  Link: ({ children }: { children: React.ReactNode }) => <a href="/skills">{children}</a>,
}));

const skill = (over: Partial<CopilotSkillDTO>): CopilotSkillDTO => ({
  skillId: "s1",
  name: "Refunds",
  description: "How a refund is decided.",
  semver: "1.0.0",
  systems: [],
  enabled: false,
  ...over,
});

function renderSetting() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <CopilotSkillsSetting />
    </QueryClientProvider>,
  );
}

describe("CopilotSkillsSetting", () => {
  const owners = vi.fn();
  const skills = (rows: CopilotSkillDTO[]) =>
    get.mockImplementation((path: string) =>
      Promise.resolve(path === "/settings/copilot/personal-skills" ? owners() : rows),
    );

  beforeEach(() => {
    owners.mockReset().mockReturnValue([]);
    get.mockReset();
    put.mockReset().mockResolvedValue({});
    may.mockReset().mockReturnValue(true);
  });

  it("lists the skills with their state and switches one on", async () => {
    skills([skill({}), skill({ skillId: "s2", name: "Quotes", enabled: true, systems: ["odoo"] })]);
    renderSetting();
    expect(await screen.findByText("1 of 2 on")).toBeInTheDocument();
    // A skill that calls a system says who it works for.
    expect(screen.getByText(/Uses odoo: only for a person who may use it/)).toBeInTheDocument();

    const refunds = screen.getByRole("switch", { name: "Offer Refunds in the Copilot" });
    expect(refunds).not.toBeChecked();
    expect(screen.getByRole("switch", { name: "Offer Quotes in the Copilot" })).toBeChecked();
    fireEvent.click(refunds);
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("/settings/copilot/skills/s1", { enabled: true }),
    );
  });

  it("says when the Copilot runs an older version and moves it on request", async () => {
    skills([skill({ enabled: true, semver: "1.1.0", pinnedSemver: "1.0.0" })]);
    renderSetting();
    const row = (await screen.findByText("Refunds")).closest("li") as HTMLElement;
    expect(within(row).getByText(/uses version 1\.0\.0; 1\.1\.0 is published/)).toBeInTheDocument();
    fireEvent.click(within(row).getByRole("button", { name: "Update" }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("/settings/copilot/skills/s1", { enabled: true }),
    );
  });

  it("switches every skill on at once, and with a filter only the ones shown", async () => {
    skills(
      Array.from({ length: 9 }, (_, i) =>
        skill({ skillId: `s${i}`, name: `Skill ${i}`, enabled: i === 0 }),
      ),
    );
    renderSetting();
    fireEvent.click(await screen.findByRole("button", { name: "Switch all on" }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("/settings/copilot/skills", { enabled: true }),
    );

    fireEvent.change(screen.getByRole("searchbox", { name: "Filter skills" }), {
      target: { value: "skill 0" },
    });
    // The one shown is on already: nothing to switch on, one to switch off.
    expect(screen.getByRole("button", { name: "Switch these 1 on" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Switch these 1 off" }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("/settings/copilot/skills", {
        enabled: false,
        skillIds: ["s0"],
      }),
    );
  });

  it("shows the list read-only to somebody who may not manage settings", async () => {
    may.mockReturnValue(false);
    skills([skill({ enabled: true, semver: "1.1.0", pinnedSemver: "1.0.0" })]);
    renderSetting();
    expect(await screen.findByRole("switch")).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Update" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Switch all/ })).toBeNull();
  });

  it("points to the skills page when there is none, and filters a long list", async () => {
    skills([]);
    const first = renderSetting();
    expect(await screen.findByText(/no skills yet/)).toBeInTheDocument();
    first.unmount();

    skills(Array.from({ length: 9 }, (_, i) => skill({ skillId: `s${i}`, name: `Skill ${i}` })));
    renderSetting();
    fireEvent.change(await screen.findByRole("searchbox", { name: "Filter skills" }), {
      target: { value: "skill 7" },
    });
    expect(screen.getAllByRole("switch")).toHaveLength(1);
    expect(screen.getByText("Skill 7")).toBeInTheDocument();
  });
});

describe("CopilotSkillsSetting: personal skills", () => {
  it("shows an admin whose skills exist and their names, nothing more", async () => {
    get.mockReset().mockImplementation((path: string) =>
      Promise.resolve(
        path === "/settings/copilot/personal-skills"
          ? [
              { memberId: "a", memberName: "Lisa", name: "My offers", enabled: true },
              { memberId: "a", memberName: "Lisa", name: "Follow-ups", enabled: false },
              { memberId: "b", memberName: "Omar", name: "Reviews", enabled: true },
            ]
          : [skill({})],
      ),
    );
    may.mockReset().mockReturnValue(true);
    renderSetting();
    expect(await screen.findByText("Personal skills: 3 by 2 people")).toBeInTheDocument();
    const list = screen.getByTestId("copilot-personal-skills");
    expect(within(list).getByText("My offers")).toBeInTheDocument();
    expect(within(list).getByText("Lisa · off")).toBeInTheDocument();
  });
});

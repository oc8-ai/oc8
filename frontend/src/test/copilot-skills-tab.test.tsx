import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { CopilotSkillsTab } from "@/components/copilot-skills-tab";
import type { CopilotMySkillsDTO } from "@/lib/hooks-copilot";

// A person's own skill set for their Copilot: organisation skills they switch
// on for themselves, and skills they write.

const { get, put, post, patch, del } = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  del: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: {
    get: (path: string) => get(path),
    put: (path: string, body: unknown) => put(path, body),
    post: (path: string, body: unknown) => post(path, body),
    patch: (path: string, body: unknown) => patch(path, body),
    delete: (path: string) => del(path),
  },
}));

const SKILLS: CopilotMySkillsDTO = {
  maxOwn: 30,
  organisation: [
    {
      skillId: "o1",
      name: "Refunds",
      description: "Refund rules.",
      systems: [],
      state: "everyone",
    },
    { skillId: "o2", name: "Quotes", description: "", systems: ["odoo"], state: "off" },
  ],
  own: [
    {
      id: "m1",
      name: "My offers",
      description: "How I write offers.",
      instructions: "Open with the goal.",
      enabled: true,
      updatedAt: "2026-12-02T10:00:00Z",
    },
  ],
};

function renderTab() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <CopilotSkillsTab />
    </QueryClientProvider>,
  );
}

describe("CopilotSkillsTab", () => {
  beforeEach(() => {
    for (const mock of [get, put, post, patch, del]) mock.mockReset().mockResolvedValue({});
    get.mockResolvedValue(SKILLS);
  });

  it("switches an organisation skill on for me, and leaves an admin's switch alone", async () => {
    renderTab();
    const everyone = await screen.findByRole("switch", { name: "Use Refunds in my Copilot" });
    expect(everyone).toBeChecked();
    expect(everyone).toBeDisabled();
    expect(screen.getByText("On for everyone in your organisation.")).toBeInTheDocument();
    expect(screen.getByText(/Uses odoo: works where you may use it/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("switch", { name: "Use Quotes in my Copilot" }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("/copilot/skills/organisation/o2", { enabled: true }),
    );
  });

  it("writes a new skill of my own", async () => {
    renderTab();
    fireEvent.click(await screen.findByRole("button", { name: /New skill/ }));
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Follow-ups" } });
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Remind after three days." },
    });
    fireEvent.click(save);
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/copilot/skills/own", {
        name: "Follow-ups",
        description: "",
        instructions: "Remind after three days.",
      }),
    );
    // Saved: the form closes.
    await waitFor(() => expect(screen.queryByLabelText("Instructions")).toBeNull());
  });

  it("edits, switches off and deletes one of my own", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    renderTab();
    const row = (await screen.findByText("My offers")).closest("li") as HTMLElement;

    fireEvent.click(within(row).getByRole("switch"));
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith("/copilot/skills/own/m1", { enabled: false }),
    );

    fireEvent.click(within(row).getByRole("button", { name: "Edit My offers" }));
    const text = screen.getByLabelText("Instructions");
    expect(text).toHaveValue("Open with the goal.");
    fireEvent.change(text, { target: { value: "Open with the customer's goal." } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith("/copilot/skills/own/m1", {
        name: "My offers",
        description: "How I write offers.",
        instructions: "Open with the customer's goal.",
      }),
    );

    fireEvent.click(await screen.findByRole("button", { name: "Delete My offers" }));
    await waitFor(() => expect(del).toHaveBeenCalledWith("/copilot/skills/own/m1"));
  });

  it("says in the server's words why a skill was refused, and stops at the limit", async () => {
    const { ApiError } = await import("@/lib/api");
    const { toast } = await import("sonner");
    const error = vi.spyOn(toast, "error").mockImplementation(() => "");
    post.mockRejectedValue(
      new ApiError("x", 409, {
        detail: { error: "name_taken", message: "You already have a skill with this name." },
      }),
    );
    const first = renderTab();
    fireEvent.click(await screen.findByRole("button", { name: /New skill/ }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "My offers" } });
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "x" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(error).toHaveBeenCalledWith("You already have a skill with this name."),
    );
    // Refused: what was typed stays.
    expect(screen.getByLabelText("Name")).toHaveValue("My offers");
    first.unmount();

    get.mockResolvedValue({ ...SKILLS, maxOwn: 1 });
    renderTab();
    expect(await screen.findByRole("button", { name: /New skill/ })).toBeDisabled();
  });
});

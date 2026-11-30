// The hire wizard's start step: "From scratch" first, then every installed
// agent template as a tile, searchable and paged.
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { AgentTemplateGallery } from "@/components/agent-template-gallery";

const many = Array.from({ length: 19 }, (_, i) => ({
  capaId: `c${i}`,
  label: `Template ${String(i).padStart(2, "0")}`,
  summary: `Does thing ${i}`,
  personal: false,
}));

describe("AgentTemplateGallery", () => {
  it("shows From scratch as the first tile of the same grid, beside 7 templates a page", () => {
    render(<AgentTemplateGallery templates={many} selected="" onSelect={() => {}} />);
    expect(screen.getByRole("button", { name: /From scratch/i })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByText("Page 1 of 3")).toBeInTheDocument();
    // One grid: "From scratch" and the templates are siblings, scratch first.
    const scratch = screen.getByRole("button", { name: /From scratch/i });
    const first = screen.getByRole("button", { name: /Template 00/ });
    expect(scratch.parentElement).toBe(first.parentElement);
    expect(scratch.parentElement?.firstElementChild).toBe(scratch);
    expect(screen.queryByRole("button", { name: /Template 07/ })).toBeNull();
    expect(screen.getByRole("button", { name: /Template 00/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Template 08/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Next page/i }));
    expect(screen.getByRole("button", { name: /Template 07/ })).toBeInTheDocument();
    // Still first on the next page.
    expect(screen.getByRole("button", { name: /From scratch/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Previous page/i })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: /Next page/i }));
    expect(screen.getByText("Page 3 of 3")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Next page/i })).toBeDisabled();
  });

  it("filters by name or description and goes back to the first page", () => {
    render(<AgentTemplateGallery templates={many} selected="" onSelect={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /Next page/i }));
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "thing 17" } });
    expect(screen.getByRole("button", { name: /Template 17/ })).toBeInTheDocument();
    expect(screen.queryByText(/Page \d of/)).toBeNull();
  });

  it("lists personal templates first and tags them", () => {
    const onSelect = vi.fn();
    render(
      <AgentTemplateGallery
        templates={[
          ...many.slice(0, 2),
          { capaId: "p", label: "Zeta mail", summary: "", personal: true },
        ]}
        selected=""
        onSelect={onSelect}
      />,
    );
    // After "From scratch" (selected), the personal template leads.
    const tiles = screen.getAllByRole("button", { pressed: false });
    expect(tiles[0]).toHaveTextContent(/Zeta mail/);
    expect(tiles[0]).toHaveTextContent(/Personal/);
    fireEvent.click(tiles[0]);
    expect(onSelect).toHaveBeenCalledWith("p");
  });
});

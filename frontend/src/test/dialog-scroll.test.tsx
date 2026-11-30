import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";

describe("DialogContent", () => {
  it("stays inside the viewport and scrolls a long form", () => {
    render(
      <Dialog open>
        <DialogContent>
          <DialogTitle>Long</DialogTitle>
        </DialogContent>
      </Dialog>,
    );
    const dialog = screen.getByRole("dialog");
    expect(dialog.className).toContain("max-h-[calc(100dvh-2rem)]");
    expect(dialog.className).toContain("overflow-y-auto");
  });

  it("keeps a dialog's own overflow and height", () => {
    render(
      <Dialog open>
        <DialogContent className="max-h-[85dvh] overflow-hidden">
          <DialogTitle>Own</DialogTitle>
        </DialogContent>
      </Dialog>,
    );
    const dialog = screen.getByRole("dialog");
    expect(dialog.className).toContain("max-h-[85dvh]");
    expect(dialog.className).not.toContain("overflow-y-auto");
    expect(dialog.className).not.toContain("100dvh");
  });
});

import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "@/lib/i18n";

vi.mock("@tanstack/react-router", () => ({
  Link: ({ children, to, ...rest }: { children: ReactNode; to: string }) => (
    <a href={to} {...rest}>
      {children}
    </a>
  ),
}));
vi.mock("@/components/dashboard/widgets/approvals-widget", () => ({
  ApprovalsWidgetBody: ({ inline }: { inline?: boolean }) => (
    <section aria-label="queue" data-inline={String(!!inline)} />
  ),
}));

import { MyWorkSheet } from "@/components/my-work-sheet";

describe("MyWorkSheet", () => {
  it("shows the queue inline and links to the full page", () => {
    render(
      <LanguageProvider>
        <MyWorkSheet open onOpenChange={vi.fn()} />
      </LanguageProvider>,
    );
    expect(screen.getByLabelText("queue")).toHaveAttribute("data-inline", "true");
    expect(screen.getByRole("link")).toHaveAttribute("href", "/workspace");
  });

  it("loads nothing while closed", () => {
    render(
      <LanguageProvider>
        <MyWorkSheet open={false} onOpenChange={vi.fn()} />
      </LanguageProvider>,
    );
    expect(screen.queryByLabelText("queue")).not.toBeInTheDocument();
  });
});

// "Womit soll er arbeiten?" as a gallery of systems: the template picker's
// tiles, search and pages, plus filter chips.
import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, fetchSystemIcon: () => Promise.resolve(null) };
});

import { type GallerySystem, SystemGallery } from "@/components/systems/system-gallery";
import type { SystemEntry, SystemScope } from "@/lib/systems";

function entry(
  name: string,
  label: string,
  category: string | null,
  connectedScope: SystemScope | null = null,
): SystemEntry {
  return {
    name,
    label,
    summary: `${label} summary`,
    summaryTranslations: {},
    category,
    kind: "credential",
    toolKey: name,
    credentialType: `${name}_login`,
    credentialFields: [],
    installed: false,
    enabled: false,
    capaId: null,
    connectVia: "window",
    scopes: { agent: null, department: null, org: null },
    connectedScope,
    connectedCredentialId: connectedScope ? `cred-${name}` : null,
  };
}

function system(e: SystemEntry, extra: Partial<GallerySystem> = {}): GallerySystem {
  return {
    entry: e,
    key: e.toolKey,
    label: e.label,
    summary: e.summary,
    category: e.category,
    inUse: false,
    pending: false,
    ...extra,
  };
}

function renderGallery(systems: GallerySystem[], onPick = vi.fn()) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <SystemGallery systems={systems} onPick={onPick} />
    </QueryClientProvider>,
  );
  return onPick;
}

const tileNames = () =>
  screen
    .getAllByRole("button")
    .map((b) => b.querySelector("[data-tile-title]")?.textContent)
    .filter(Boolean);

describe("SystemGallery", () => {
  it("filters by chip and goes back to the first page", () => {
    const systems = [
      ...Array.from({ length: 12 }, (_, i) =>
        system(entry(`crm${i}`, `Crm ${String(i).padStart(2, "0")}`, "crm")),
      ),
      system(entry("odoo", "Odoo", "erp", "department")),
      system(entry("slack", "Slack", "communication")),
    ];
    renderGallery(systems);
    const chips = screen.getByRole("group", { name: "Filter" });
    expect(
      within(chips)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["All", "Connected", "Communication", "CRM", "ERP"]);
    expect(within(chips).getByRole("button", { name: "All" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    fireEvent.click(screen.getByRole("button", { name: /Next page/i }));
    expect(screen.getByText("Page 2 of 2")).toBeInTheDocument();

    fireEvent.click(within(chips).getByRole("button", { name: "ERP" }));
    expect(within(chips).getByRole("button", { name: "ERP" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(tileNames()).toEqual(["Odoo"]);

    fireEvent.click(within(chips).getByRole("button", { name: "CRM" }));
    expect(screen.getByText("Page 1 of 2")).toBeInTheDocument();

    fireEvent.click(within(chips).getByRole("button", { name: "Connected" }));
    expect(tileNames()).toEqual(["Odoo"]);
  });

  it("lists in-use systems first and marks them", () => {
    const onPick = renderGallery([
      system(entry("asana", "Asana", "office")),
      system(entry("brevo", "Brevo", "crm", "org")),
      system(entry("zammad", "Zammad", "crm", "agent"), { inUse: true }),
      system(entry("hubspot", "Hubspot", "crm"), { pending: true }),
    ]);
    expect(tileNames()).toEqual(["Zammad", "Hubspot", "Brevo", "Asana"]);
    const zammad = screen.getByRole("button", { name: /Zammad/ });
    expect(zammad).toHaveAttribute("aria-pressed", "true");
    expect(zammad).toHaveTextContent("In use · Only this agent");
    expect(screen.getByRole("button", { name: /Hubspot/ })).toHaveTextContent("Connecting on hire");
    expect(screen.getByRole("button", { name: /Brevo/ })).toHaveTextContent("Connected");
    expect(screen.getByRole("button", { name: /Brevo/ })).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("button", { name: /Asana/ })).toHaveTextContent("Connect new");
    fireEvent.click(screen.getByRole("button", { name: /Asana/ }));
    expect(onPick).toHaveBeenCalledWith(expect.objectContaining({ key: "asana" }));
  });

  it("pages 8 at a time with search", () => {
    renderGallery(
      Array.from({ length: 19 }, (_, i) =>
        system(entry(`s${i}`, `System ${String(i).padStart(2, "0")}`, "crm")),
      ),
    );
    expect(screen.getByText("Page 1 of 3")).toBeInTheDocument();
    expect(tileNames()).toHaveLength(8);
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "System 17" } });
    expect(tileNames()).toEqual(["System 17"]);
    expect(screen.queryByText(/Page \d of/)).toBeNull();
  });

  it("keeps custom servers under More", () => {
    renderGallery([
      system(entry("odoo", "Odoo", "erp")),
      {
        entry: null,
        key: "my-server",
        label: "my-server",
        summary: "",
        category: null,
        inUse: false,
        pending: false,
      },
    ]);
    const chips = screen.getByRole("group", { name: "Filter" });
    fireEvent.click(within(chips).getByRole("button", { name: "More" }));
    expect(tileNames()).toEqual(["my-server"]);
    expect(screen.getByRole("button", { name: /my-server/ })).toHaveTextContent("Connected");
  });

  it("says why a muted system cannot be picked and does not pick it", () => {
    const onPick = renderGallery([
      system(entry("gws", "Google", "office"), { muted: "A person signs in." }),
    ]);
    const tile = screen.getByRole("button", { name: /Google/ });
    expect(tile).toHaveTextContent("A person signs in.");
    fireEvent.click(tile);
    expect(onPick).not.toHaveBeenCalled();
  });
});

import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "@/lib/i18n";
import type { Approval } from "@/lib/hooks";

const state = vi.hoisted(() => ({
  fetched: [] as string[],
}));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    fetchPreviewImage: async (id: string) => {
      state.fetched.push(id);
      return new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: "image/png" });
    },
  };
});
vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useDecideApproval: () => ({ mutate: vi.fn(), isPending: false }),
    useStanding: () => ({ seats: [], decidesEverywhere: true }),
  };
});

import { HeldCallCard } from "@/components/conversation/held-call-card";
import { fileSize } from "@/components/conversation/held-file-preview";

const upload: Approval = {
  id: "ap-2",
  agentId: "ag-1",
  title: "Erika wants to call files_update_content",
  detail: "Replace the deck?",
  amount: null,
  time: "",
  status: "pending",
  actionType: "tool_send",
  runId: "run-1",
  departmentId: "dept-1",
  toolName: "files_update_content",
  toolArguments: { itemId: "01ABC", file: "f-1" },
  heldFile: {
    fileId: "f-1",
    name: "Q3 deck.pptx",
    size: 2_500_000,
    mimeType: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    target: "itemId: 01ABC",
  },
};

function renderCard(approval: Approval, lang: "de" | "en" = "de") {
  window.localStorage.setItem("oc8-lang", lang);
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <LanguageProvider>
        <HeldCallCard approval={approval} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
}

describe("the file on a held upload's card", () => {
  beforeEach(() => {
    state.fetched = [];
    URL.createObjectURL = vi.fn((b: Blob) => `blob:${b.size}`) as typeof URL.createObjectURL;
    URL.revokeObjectURL = vi.fn();
  });

  it("names the file, its size and where it goes", () => {
    renderCard({ ...upload, previews: [] }, "en");
    expect(screen.getByText("Q3 deck.pptx")).toBeInTheDocument();
    expect(screen.getByText("2.4 MB")).toBeInTheDocument();
    expect(screen.getByText("Target: itemId: 01ABC")).toBeInTheDocument();
  });

  it("shows up to three page images rendered by oc8", async () => {
    renderCard({ ...upload, previews: ["p1", "p2", "p3", "p4"] });
    await waitFor(() => expect(screen.getAllByRole("img")).toHaveLength(3));
    expect(state.fetched).toEqual(["p1", "p2", "p3"]);
    expect(screen.getAllByRole("img")[0]).toHaveAttribute("alt", "Seite 1 · Q3 deck.pptx");
  });

  it("says when there is no preview, in German and English", () => {
    const none = { ...upload, previews: [], previewNote: "The file could not be rendered." };
    const { unmount } = renderCard(none);
    expect(screen.getByText("Vorschau nicht verfügbar")).toBeInTheDocument();
    unmount();
    renderCard(none, "en");
    expect(screen.getByText("Preview not available")).toBeInTheDocument();
    expect(screen.queryAllByRole("img")).toHaveLength(0);
  });

  it("says a preview is coming while it renders", () => {
    renderCard({ ...upload, previews: null });
    expect(screen.getByText("Vorschau wird erstellt …")).toBeInTheDocument();
    expect(state.fetched).toEqual([]);
  });

  it("shows nothing of the kind for a call that sends no file", () => {
    renderCard({ ...upload, heldFile: null, previews: null });
    expect(screen.queryByText("Q3 deck.pptx")).toBeNull();
    expect(screen.queryByText("Vorschau wird erstellt …")).toBeNull();
  });
});

describe("fileSize", () => {
  it("reads like a size", () => {
    expect(fileSize(900)).toBe("900 B");
    expect(fileSize(2048)).toBe("2.0 KB");
    expect(fileSize(2_500_000)).toBe("2.4 MB");
  });
});

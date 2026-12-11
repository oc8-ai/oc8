// Small parts of "agents as templates": what a copy leaves out (knowledge,
// skills and the source's rules), a copied trigger's condition shown in the
// wizard, and the template catalog refreshed after the sharing switch.
import { render, renderHook, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

const put = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, put } };
});

import "./setup";
import { TemplateTriggerList } from "@/components/template-trigger-settings";
import { useSetTemplateSharing } from "@/lib/hooks-agent-detail";
import { droppedNote } from "@/lib/hooks-agent-templates";

const en = (text: string) => text;
const de = (_en: string, text?: string) => text ?? _en;

describe("droppedNote", () => {
  it("says how many of the source's rules do not fit, as a sentence of its own", () => {
    expect(droppedNote({ knowledge: 0, skills: 0, rules: 2 }, en)).toBe(
      "2 rules not carried over — they do not fit this department.",
    );
    expect(droppedNote({ knowledge: 1, skills: 0, rules: 3 }, de)).toBe(
      "1 Wissensquellen nicht übernommen — kein Zugriff · 3 Regeln nicht übernommen — sie passen nicht zu dieser Abteilung.",
    );
  });

  it("says nothing when nothing is left out, rules unknown included", () => {
    expect(droppedNote({ knowledge: 0, skills: 0 }, en)).toBe("");
    expect(droppedNote({ knowledge: 0, skills: 0, rules: 0 }, en)).toBe("");
  });
});

describe("TemplateTriggerList", () => {
  it("shows a copied event trigger's condition read-only", () => {
    render(
      <TemplateTriggerList
        rows={[
          {
            index: 0,
            trigger: {
              kind: "event",
              taskText: "Answer the issue",
              source: "github",
              eventType: "issue.opened",
              precondition: "only bugs",
            },
          },
          { index: 1, trigger: { kind: "cron", taskText: "Weekly", cronExpression: "0 9 * * 1" } },
        ]}
        edited={{}}
        onEdit={() => {}}
      />,
    );
    expect(screen.getByText("Only if: only bugs")).toBeInTheDocument();
    expect(screen.getAllByText(/Only if:/)).toHaveLength(1);
  });
});

describe("useSetTemplateSharing", () => {
  it("refreshes the template catalog", async () => {
    put.mockResolvedValue({ id: "a1" });
    const qc = new QueryClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(() => useSetTemplateSharing("a1"), { wrapper });
    result.current.mutate({ enabled: true });
    await waitFor(() => expect(spy).toHaveBeenCalledWith({ queryKey: ["agent-templates"] }));
    expect(put).toHaveBeenCalledWith("/agents/a1/template-sharing", { enabled: true });
  });
});

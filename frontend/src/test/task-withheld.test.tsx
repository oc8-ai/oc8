// A task whose title is not for the reader (`contentHidden`, R101): the
// department's board and the dashboard's say so in its place, and keep who
// works on it, where and since when.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const get = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  api: { get, post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

import { TaskBoardWidget } from "@/components/dashboard/widgets/task-board-widget";
import { LanguageProvider } from "@/lib/i18n";
import { DepartmentTaskBoard } from "@/routes/departments.$id";

const TEXT = {
  de: "Dieser Inhalt ist für dich nicht freigegeben.",
  en: "This content isn't shared with you.",
};

const HIDDEN = {
  id: "t1",
  title: "",
  state: "in_progress",
  column: "in_progress",
  departmentId: "d",
  departmentName: "Vertrieb",
  agentId: "a",
  agentName: "Nora",
  createdAt: new Date(Date.now() - 5 * 60_000).toISOString(),
  meta: null,
  recordUrl: null,
  titleTranslations: {},
  metaTranslations: {},
  contentHidden: true,
};
const SHOWN = { ...HIDDEN, id: "t2", title: "Clean the list", contentHidden: false };

const show = (ui: React.ReactElement) =>
  render(
    <LanguageProvider>
      <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>
    </LanguageProvider>,
  );

beforeEach(() => {
  const tasks = [HIDDEN, SHOWN];
  get.mockImplementation((path: string) => {
    if (path.includes("/board")) return Promise.resolve({ tasks, totals: { in_progress: 2 } });
    if (path.startsWith("/tasks")) return Promise.resolve(tasks);
    return Promise.resolve({ items: [], total: 0 });
  });
});
afterEach(() => window.localStorage.removeItem("oc8-lang"));

describe.each(["de", "en"] as const)("a task whose title is withheld (%s)", (lang) => {
  beforeEach(() => window.localStorage.setItem("oc8-lang", lang));

  it("says so on the dashboard's board, with agent, department and age", async () => {
    show(<TaskBoardWidget config={{}} onConfigChange={() => {}} />);
    expect(await screen.findByText("Clean the list")).toBeInTheDocument();
    const notice = screen.getAllByText(TEXT[lang]);
    expect(notice).toHaveLength(1);
    const card = notice[0].parentElement!;
    for (const kept of ["Vertrieb", "Nora", "5m"]) expect(card).toHaveTextContent(kept);
  });

  it("says so on the department's board", async () => {
    show(<DepartmentTaskBoard departmentId="d" contentHidden={false} members={[]} />);
    expect(await screen.findByText("Clean the list")).toBeInTheDocument();
    expect(screen.getAllByText(TEXT[lang])).toHaveLength(1);
  });
});

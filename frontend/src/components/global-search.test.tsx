// Cmd-K also finds what is in the connected systems, as far as the person may
// see it: asked of the server, unlike everything else in the box.
import { QueryClient, QueryClientProvider, onlineManager } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { get, navigate } = vi.hoisted(() => ({ get: vi.fn(), navigate: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get },
}));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  useNavigate: () => navigate,
}));

import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";
import { GlobalSearch } from "./global-search";

const found = (over: object = {}) => ({
  hits: [
    {
      record: { refId: "r1", system: "erp", kind: "company", name: "Solar21 GmbH" },
      systems: ["erp", "desk"],
    },
  ],
  more: false,
  silent: [],
  byOwnLogin: false,
  ...over,
});

let on: boolean;
let answer: () => unknown;
const searches = () =>
  get.mock.calls.map(([path]) => path as string).filter((p) => p.startsWith("/world/search"));

beforeEach(() => {
  window.localStorage.clear();
  // cmdk brings the chosen entry into view; jsdom has no such thing.
  Element.prototype.scrollIntoView = vi.fn();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  on = true;
  answer = () => found();
  navigate.mockReset();
  get.mockReset().mockImplementation(async (path: string) => {
    if (path === "/me") return { subject: "anna", memberId: "m1" };
    if (path === "/governance") return { callerPermissions: ["world:view"] };
    if (path === "/world/state") return { on, mayCorrect: false, kinds: ["company"] };
    if (path.startsWith("/world/search")) return answer();
    if (path.startsWith("/i18n")) return { locales: [] };
    if (path.startsWith("/agents"))
      return { items: [{ id: "a1", name: "Solar agent" }], totalCount: 1 };
    if (path.startsWith("/departments") || path.startsWith("/knowledge"))
      return { items: [], totalCount: 0 };
    return [];
  });
});
afterEach(() => {
  vi.useRealTimers();
});

async function search(word: string, lang = "en") {
  window.localStorage.setItem("oc8-lang", lang);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <LanguageProvider>
        <GlobalSearch />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  await waitFor(() => expect(get).toHaveBeenCalledWith("/world/state"));
  await act(async () => undefined);
  fireEvent.keyDown(document, { key: "k", metaKey: true });
  fireEvent.change(await screen.findByRole("combobox"), { target: { value: word } });
  await act(() => vi.advanceTimersByTimeAsync(400));
}

describe("GlobalSearch", () => {
  it.each([
    ["en", "Company · erp · desk"],
    ["de", "Unternehmen · erp · desk"],
  ])("finds a thing beside the rest and opens its page (%s)", async (lang, about) => {
    await search("solar", lang);
    const hit = await screen.findByText("Solar21 GmbH");
    expect(screen.getByText("Solar agent")).toBeInTheDocument();
    expect(screen.getByText(about)).toBeInTheDocument();
    expect(searches()).toEqual(["/world/search?q=solar&limit=5"]);
    fireEvent.click(hit);
    expect(navigate).toHaveBeenCalledWith({ to: "/overview/$refId", params: { refId: "r1" } });
  });

  it("shows a hit that was found by something else than its name", async () => {
    await search("de123456789");
    expect(await screen.findByText("Solar21 GmbH")).toBeInTheDocument();
  });

  it("asks nothing for one letter", async () => {
    await search("s");
    expect(searches()).toEqual([]);
  });

  it("asks nothing where the overview is off", async () => {
    on = false;
    await search("solar");
    expect(searches()).toEqual([]);
  });

  it("does not say that there is nothing while it still asks", async () => {
    answer = () => new Promise(() => undefined);
    await search("zzz");
    expect(await screen.findByText("Searching…")).toBeInTheDocument();
    expect(screen.queryByText("No results")).not.toBeInTheDocument();
  });

  it("names a system that did not answer", async () => {
    answer = () => found({ hits: [], silent: ["erp"] });
    await search("zzz");
    expect(await screen.findByText(/No answer from erp/)).toBeInTheDocument();
  });

  it("says so when the overview could not be searched", async () => {
    answer = () => {
      throw new ApiError("x", 400);
    };
    await search("zzz");
    expect(await screen.findByText("The company overview could not be searched.")).toBeVisible();
  });

  it("leads on to the page when there is more", async () => {
    answer = () => found({ more: true });
    await search("solar");
    fireEvent.click(await screen.findByText("Search on in the company overview"));
    expect(navigate).toHaveBeenCalledWith({ to: "/overview", search: { q: "solar" } });
  });

  it("keeps the hits when a space is typed after the word", async () => {
    await search("solar");
    await screen.findByText("Solar21 GmbH");
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "solar " } });
    await act(() => vi.advanceTimersByTimeAsync(400));
    expect(screen.getByText("Solar21 GmbH")).toBeInTheDocument();
    expect(screen.getByText("Solar agent")).toBeInTheDocument();
  });

  it("shows the hits in the order of the server, the way on last", async () => {
    const ids = ["99aa", "s0la", "solar1", "a0"];
    answer = () =>
      found({
        more: true,
        hits: ids.map((refId) => ({
          record: { refId, system: "erp", kind: "company", name: `Name ${refId}` },
          systems: ["erp"],
        })),
      });
    await search("sola");
    await screen.findByText("Name a0");
    const shown = screen.getAllByRole("option").map((one) => one.textContent);
    expect(shown.slice(0, 5)).toEqual([
      ...ids.map((id) => `Name ${id}Company · erp`),
      "Search on in the company overview",
    ]);
  });

  it("does not say that something does not exist where it was only not shown", async () => {
    answer = () => found({ hits: [] });
    await search("zzz");
    expect(
      await screen.findByText("I can't find anything about this that you may see."),
    ).toBeInTheDocument();
    expect(screen.queryByText("No results")).not.toBeInTheDocument();
  });

  it("says so when there is no connection", async () => {
    await search("solar");
    act(() => onlineManager.setOnline(false));
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "wind" } });
    await act(() => vi.advanceTimersByTimeAsync(400));
    expect(screen.getByText("No connection. This goes on by itself.")).toBeInTheDocument();
    act(() => onlineManager.setOnline(true));
  });
});

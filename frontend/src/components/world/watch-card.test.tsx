// The card on which a person says yes to a watch Oscar prepared, or to its end.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRouter,
} from "@tanstack/react-router";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { get, post, patch, remove } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  remove: vi.fn(),
}));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get, post, patch, delete: remove },
}));

import { RUN_COMPONENT_REGISTRY } from "@/components/run-record-card";
import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";
import { WatchCard } from "./watch-card";

const [R1, W1] = ["00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000011"];
const PAID = { kind: "invoice", what: "paid" };
const NEW = { do: "create", refId: R1, events: [PAID], link: null };
const record = { refId: R1, kind: "company", name: "Solar21" };
const watch = (over: object = {}) => ({
  id: W1,
  on: { kind: "thing", record, listKind: null },
  events: [PAID],
  openOnly: false,
  link: null,
  name: null,
  ownLogin: false,
  ownLoginRefused: false,
  state: "on",
  newSince: null,
  agent: null,
  agentFinds: null,
  agentRests: null,
  ...over,
});
let watches: object[];
let thing: () => Promise<unknown>;

beforeEach(() => {
  vi.clearAllMocks();
  watches = [];
  thing = () => Promise.resolve({ ...record, records: [record] });
  get.mockImplementation((path: string) => {
    if (path === "/world/watches") return Promise.resolve(watches);
    if (path.startsWith("/world/things/")) return thing();
    return Promise.resolve({ subject: "u1", memberId: "m1", permissions: [] });
  });
});

function show(...cards: Record<string, unknown>[]) {
  const root = createRootRoute({
    component: () => cards.map((props, n) => <WatchCard key={n} props={props} />),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory() });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <LanguageProvider>
        <RouterProvider router={router as never} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
}
const ready = async (name: string) => {
  const button = await screen.findByRole("button", { name });
  await waitFor(() => expect(button).toHaveAttribute("aria-disabled", "false"));
  return button;
};

describe("the card of a watch", () => {
  it("is one the chat knows", () => {
    expect(RUN_COMPONENT_REGISTRY.watch_card).toBe(WatchCard);
  });

  it("starts nothing before the button, then exactly what it shows, without the own login", async () => {
    show(NEW);
    const button = await ready("Start watching");
    expect(screen.getByText("Solar21")).toBeInTheDocument();
    expect(screen.getByText(/an invoice is paid/)).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
    post.mockImplementation(() => {
      watches = [watch()];
      return Promise.resolve(watch());
    });
    fireEvent.click(button);
    fireEvent.click(button);
    expect(await screen.findByText(/oc8 is watching this now/)).toBeInTheDocument();
    expect(post.mock.calls).toEqual([
      ["/world/watches", { refId: R1, events: [PAID], link: null, ownLogin: false }],
    ]);
  });

  it("offers no second one where it is there already", async () => {
    watches = [watch()];
    show(NEW);
    expect(await screen.findByText(/oc8 is watching this now/)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("no longer says it is watched once it was ended elsewhere", async () => {
    show(NEW, { do: "end", watchId: W1 });
    post.mockImplementation(() => {
      watches = [watch()];
      return Promise.resolve(watch());
    });
    remove.mockImplementation(() => {
      watches = [];
      return Promise.resolve();
    });
    fireEvent.click(await ready("Start watching"));
    fireEvent.click(await ready("End this watch"));
    expect(await screen.findByText(/The watch from here has ended/)).toBeInTheDocument();
    expect(screen.queryByText(/oc8 is watching this now/)).toBeNull();
    await ready("Start watching");
  });

  it("believes no list that was read before the answer came", async () => {
    const [CREATED, second] = [{ kind: "invoice", what: "created" }, `${W1.slice(0, -1)}2`];
    show(NEW, { ...NEW, events: [CREATED] });
    await waitFor(() => expect(screen.getAllByRole("button")).toHaveLength(2));
    const [one, other] = screen.getAllByRole("button");
    await waitFor(() => expect(other).toHaveAttribute("aria-disabled", "false"));
    // Of the list that is asked for after the first, and of the second watch.
    const lists: ((found: object[]) => void)[] = [];
    let answer: (made: object) => void = () => undefined;
    get.mockImplementation((path: string) =>
      path === "/world/watches"
        ? new Promise((resolve) => lists.push(resolve))
        : Promise.resolve({ ...record, records: [record] }),
    );
    post.mockResolvedValueOnce(watch());
    post.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    fireEvent.click(one);
    await waitFor(() => expect(lists).toHaveLength(1));
    await waitFor(() => expect(other).toHaveAttribute("aria-disabled", "false"));
    fireEvent.click(other);
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    await act(async () => {
      // Later than the press, and without the second.
      await new Promise((resolve) => setTimeout(resolve, 5));
      lists[0]([watch()]);
      await new Promise((resolve) => setTimeout(resolve, 5));
      answer(watch({ id: second, events: [CREATED] }));
    });
    await waitFor(() => expect(lists).toHaveLength(2));
    expect(screen.queryByText(/has ended/)).toBeNull();
    expect(screen.getAllByText(/oc8 is watching this now/)).toHaveLength(2);
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("takes another one for another one", async () => {
    watches = [watch({ link: { kind: "order", open: true } }), watch({ state: "ended" })];
    show(NEW);
    await ready("Start watching");
  });

  it("says why it was refused", async () => {
    show({ do: "create", listKind: "invoice", openOnly: true, events: [PAID], link: null });
    post.mockRejectedValue(new ApiError("x", 409, { detail: { code: "too_many_watches" } }));
    fireEvent.click(await ready("Start watching"));
    expect(await screen.findByRole("alert")).toHaveTextContent("as many watches as you can");
  });

  it("offers nothing on an entry the person may not see", async () => {
    thing = () => Promise.reject(new ApiError("x", 404, { detail: { code: "nothing_to_see" } }));
    show(NEW);
    expect(
      await screen.findByText("I can't find anything about this that you may see."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("ends one only with the button", async () => {
    watches = [watch({ name: "Mine" })];
    show({ do: "end", watchId: W1 });
    const button = await ready("End this watch");
    expect(screen.getByText("Mine: Solar21")).toBeInTheDocument();
    expect(remove).not.toHaveBeenCalled();
    remove.mockImplementation(() => {
      watches = [];
      return Promise.resolve();
    });
    fireEvent.click(button);
    expect(await screen.findByText(/not among yours any more/)).toBeInTheDocument();
    expect(remove.mock.calls).toEqual([[`/world/watches/${W1}`]]);
  });

  it("shows nothing for what it cannot read", async () => {
    const { container } = show({ do: "create", refId: R1, events: [{ kind: "invoice" }] });
    await waitFor(() => expect(container.querySelector("button")).toBeNull());
    expect(get).not.toHaveBeenCalledWith("/world/watches", expect.anything());
  });
});

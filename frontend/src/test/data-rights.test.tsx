// Data rights for administrators: what a department sees without its own
// login, what one person reaches, and the agents that wait for a decision.
// Everything goes through the real hooks; only the API is a table of answers.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactElement, ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { get, put, post } = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, get, put, post } };
});
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({ children, params }: { children?: ReactNode; params?: { id?: string } }) => (
      <a href={`/agents/${params?.id}`}>{children}</a>
    ),
  };
});

import { AgentReviewList } from "@/components/data-rights/agent-review-list";
import { DepartmentAreasPanel } from "@/components/data-rights/department-areas-panel";
import { MemberReachPanel } from "@/components/data-rights/member-reach-panel";
import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";
import type { DepartmentDataRights, MemberDataRights, ReviewedAgent } from "@/lib/data-rights-api";

const AREAS = ["contacts", "sales", "accounting", "support", "projects"];
const SALES = { id: "d-sales", name: "Einkauf" };
const STOCK = { id: "d-stock", name: "Lager" };

function department(released: string[] = [], nameShared = false): DepartmentDataRights {
  return {
    ...SALES,
    systems: [
      {
        toolKey: "erp/live",
        label: "Billing",
        nameShared: false,
        areas: [{ area: "all", released: false }],
      },
      {
        toolKey: "odoo",
        label: "Odoo",
        nameShared,
        areas: AREAS.map((area) => ({ area, released: released.includes(area) })),
      },
    ],
  };
}

const NORA: ReviewedAgent = {
  id: "a-nora",
  name: "Nora",
  department: SALES,
  reviewUntil: "2027-01-05T23:30:00Z",
  systems: [
    {
      toolKey: "erp/live",
      label: "Billing",
      nameShared: false,
      areas: ["all"],
      release: { areas: [], departmentIds: [], conversations: false },
    },
    {
      toolKey: "odoo",
      label: "Odoo",
      nameShared: false,
      areas: AREAS,
      release: { areas: [], departmentIds: [], conversations: false },
    },
  ],
  departments: [{ ...SALES, canAsk: 3, members: 5 }],
};

let answers: Record<string, unknown>;
let permissions: string[];

function refused(status: number, code: string) {
  return new ApiError(JSON.stringify({ code }), status, { detail: { code } });
}

const asked = () => get.mock.calls.map(([path]) => path as string);
const askedForRights = () => asked().filter((path) => path.startsWith("/data-rights"));

function show(ui: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <LanguageProvider>
      <QueryClientProvider client={client}>{ui}</QueryClientProvider>
    </LanguageProvider>,
  );
}

beforeEach(() => {
  window.localStorage.setItem("oc8-lang", "de");
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("no catalog")));
  permissions = ["department:manage"];
  answers = {};
  get.mockReset().mockImplementation((path: string) => {
    if (path === "/governance") return Promise.resolve({ callerPermissions: permissions });
    if (path === "/me") return Promise.resolve({ organisationTimezone: "Europe/Berlin" });
    if (path.startsWith("/departments?"))
      return Promise.resolve({
        items: [
          SALES,
          STOCK,
          { id: "d-mine", name: "Privat", kind: "personal" },
          { id: "d-oscar", name: "Assistenz", kind: "assistant" },
          { id: "d-old", name: "Archiv", deletedAt: "2026-01-01T00:00:00Z" },
        ],
      });
    const answer = answers[path];
    if (answer instanceof Error) return Promise.reject(answer);
    if (answer instanceof Promise) return answer;
    return answer === undefined
      ? Promise.reject(new Error(`unexpected GET ${path}`))
      : Promise.resolve(answer);
  });
  put.mockReset().mockResolvedValue(undefined);
  post.mockReset().mockResolvedValue(undefined);
});

describe("what a department sees without a login of its own", () => {
  const PATH = "/data-rights/departments/d-sales";
  const open = () => show(<DepartmentAreasPanel departmentId="d-sales" />);
  const system = async (name: string) => within(await screen.findByRole("group", { name }));

  it("lists every system with all switches off", async () => {
    answers[PATH] = department();
    open();
    expect(
      await screen.findByRole("heading", {
        name: "Was die Abteilung ohne eigenen Login sehen darf",
      }),
    ).toBeInTheDocument();
    const odoo = await system("Odoo");
    expect(odoo.getAllByRole("switch").map((s) => s.getAttribute("aria-label"))).toEqual([
      "Kontakte",
      "Vertrieb",
      "Buchhaltung",
      "Support",
      "Projekte",
    ]);
    expect((await system("Billing")).getByRole("switch", { name: "Alles" })).not.toBeChecked();
    for (const one of screen.getAllByRole("switch")) expect(one).not.toBeChecked();
  });

  it("asks before switching on, and sends nothing on cancel", async () => {
    answers[PATH] = department();
    open();
    const one = (await system("Odoo")).getByRole("switch", { name: "Vertrieb" });
    fireEvent.click(one);
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent(
      "Alle in Einkauf sehen dann alle Datensätze aus Vertrieb in Odoo, auch über Oscar und Agenten.",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Abbrechen" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(put).not.toHaveBeenCalled();
    expect(one).not.toBeChecked();
  });

  it("keeps the other areas as they are stored now, not as the page last saw them", async () => {
    answers[PATH] = department(["contacts", "support"]);
    open();
    const odoo = await system("Odoo");
    expect(odoo.getByRole("switch", { name: "Kontakte" })).toBeChecked();
    // Somebody else withdrew the contacts since.
    answers[PATH] = department(["support"]);
    fireEvent.click(odoo.getByRole("switch", { name: "Vertrieb" }));
    fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(`${PATH}/odoo`, { areas: ["support", "sales"] }),
    );
  });

  it("switches off without a question, and encodes the system's name", async () => {
    const all = department();
    all.systems[0].areas[0].released = true;
    answers[PATH] = all;
    open();
    fireEvent.click((await system("Billing")).getByRole("switch", { name: "Alles" }));
    await waitFor(() => expect(put).toHaveBeenCalledWith(`${PATH}/erp%2Flive`, { areas: [] }));
    expect(screen.queryByRole("alertdialog")).toBeNull();
  });

  it("locks a system whose name another one has, and says what to do", async () => {
    answers[PATH] = department([], true);
    open();
    const odoo = await system("Odoo");
    for (const one of odoo.getAllByRole("switch")) expect(one).toBeDisabled();
    expect(odoo.getByText(/Benenne zuerst eines davon um/)).toBeInTheDocument();
    expect((await system("Billing")).getByRole("switch")).toBeEnabled();
  });

  it("lets nobody release an area this app cannot name", async () => {
    const found = department();
    found.systems[1].areas = [{ area: "hr", released: false }];
    answers[PATH] = found;
    open();
    const one = (await system("Odoo")).getByRole("switch", { name: "Ein anderer Bereich" });
    expect(one).toBeDisabled();
    expect(screen.queryByText(/\bhr\b/)).toBeNull();
  });

  it("says why a save was refused, never the code", async () => {
    answers[PATH] = department();
    put.mockRejectedValue(refused(409, "name_shared"));
    open();
    fireEvent.click((await system("Odoo")).getByRole("switch", { name: "Vertrieb" }));
    fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/Mehrere Systeme/);
    expect(screen.queryByText(/name_shared/)).toBeNull();
  });

  it("shows that it loads, that there is nothing, and that it failed", async () => {
    let answer: (value: unknown) => void = () => {};
    answers[PATH] = new Promise((resolve) => (answer = resolve));
    const { unmount } = open();
    expect(await screen.findByText("Wird geladen…")).toBeInTheDocument();
    answer({ ...SALES, systems: [] });
    expect(await screen.findByText(/Noch kein System mit Daten/)).toBeInTheDocument();
    unmount();
    answers[PATH] = refused(403, "forbidden");
    open();
    expect(await screen.findByRole("button", { name: "Erneut versuchen" })).toBeInTheDocument();
  });
});

describe("what a person reaches", () => {
  const PATH = "/data-rights/members/m-1";
  const REACH: MemberDataRights = {
    id: "m-1",
    name: "Bea",
    systems: [
      {
        toolKey: "crm",
        label: "CRM",
        nameShared: false,
        ownLogin: true,
        areas: [{ area: "contacts", departments: [] }],
        agents: [],
      },
      {
        toolKey: "odoo",
        label: "Odoo",
        nameShared: false,
        ownLogin: false,
        areas: [
          { area: "contacts", departments: [] },
          { area: "sales", departments: [SALES, STOCK] },
        ],
        agents: [
          {
            id: "a-nora",
            name: "Nora",
            isAssistant: false,
            areas: [
              { area: "sales", reason: "released" },
              { area: "accounting", reason: "agent_released" },
              { area: "projects", reason: "brand_new" },
            ],
            everythingReason: "review",
            further: true,
          },
          {
            id: "a-oscar",
            name: "Oscar",
            isAssistant: true,
            areas: [{ area: "sales", reason: "released" }],
            everythingReason: null,
            further: false,
          },
        ],
      },
      {
        toolKey: "billing",
        label: "Billing",
        nameShared: false,
        ownLogin: false,
        areas: [{ area: "all", departments: [] }],
        agents: [],
      },
    ],
  };
  const open = async () => {
    show(<MemberReachPanel memberId="m-1" name="Bea" />);
    fireEvent.click(await screen.findByRole("button", { name: "Was Bea erreichen kann" }));
  };

  it("asks only once it is opened, and says that it takes a moment", async () => {
    let answer: (value: unknown) => void = () => {};
    answers[PATH] = new Promise((resolve) => (answer = resolve));
    show(<MemberReachPanel memberId="m-1" name="Bea" />);
    const button = await screen.findByRole("button", { name: "Was Bea erreichen kann" });
    expect(askedForRights()).toEqual([]);
    fireEvent.click(button);
    expect(await screen.findByText(/kann das einige Sekunden dauern/)).toBeInTheDocument();
    answer(REACH);
    expect(await screen.findByRole("group", { name: "Odoo" })).toBeInTheDocument();
  });

  it("shows the own login or the releasing departments, and which agent reaches further", async () => {
    answers[PATH] = REACH;
    await open();
    const crm = await screen.findByRole("group", { name: "CRM" });
    expect(crm).toHaveTextContent("Eigener Login: ja");
    const odoo = screen.getByRole("group", { name: "Odoo" });
    expect(odoo).toHaveTextContent("Eigener Login: nein");
    expect(odoo).toHaveTextContent("Vertrieb: freigegeben für Einkauf, Lager");
    expect(odoo).not.toHaveTextContent("Kontakte: freigegeben");
    expect(odoo).toHaveTextContent("Buchhaltung: Der Agent ist für die Abteilung freigegeben");
    expect(odoo).toHaveTextContent("Alles Übrige: Der Agent wartet noch auf eine Entscheidung");
    // A reason from a later server: said neutrally, not guessed or shown raw.
    expect(odoo).toHaveTextContent("Projekte: Aus einem anderen Grund");
    expect(odoo).not.toHaveTextContent("brand_new");
    expect(odoo).not.toHaveTextContent("Oscar");
    expect(screen.getByRole("group", { name: "Billing" })).toHaveTextContent(
      "Bea erreicht hier nichts.",
    );
    expect(screen.getByText(/Jeder Bereich wird für sich geprüft/)).toBeInTheDocument();
  });

  it("names an agent on the person's own login where the person has none to show", async () => {
    answers[PATH] = {
      ...REACH,
      systems: [
        {
          ...REACH.systems[2],
          agents: [
            {
              id: "a-ed",
              name: "Ed",
              isAssistant: false,
              areas: [{ area: "all", reason: "own_login" }],
              everythingReason: null,
              further: false,
            },
          ],
        },
      ],
    };
    await open();
    const billing = await screen.findByRole("group", { name: "Billing" });
    expect(billing).toHaveTextContent("Ed");
    expect(billing).not.toHaveTextContent("erreicht hier nichts");
  });

  it("offers to try again", async () => {
    answers[PATH] = refused(403, "forbidden");
    await open();
    answers[PATH] = REACH;
    fireEvent.click(await screen.findByRole("button", { name: "Erneut versuchen" }));
    expect(await screen.findByRole("group", { name: "Odoo" })).toBeInTheDocument();
  });
});

describe("agents that wait for a decision", () => {
  const PATH = "/data-rights/review";
  const ENFORCE = "/data-rights/agents/a-nora/enforce";
  const openDialog = async () => {
    show(<AgentReviewList />);
    fireEvent.click(await screen.findByRole("button", { name: "Bewusst freigeben" }));
    const dialog = await screen.findByRole("dialog");
    // The organisation's departments have arrived.
    await within(dialog).findAllByRole("checkbox", { name: /Lager/ });
    return dialog;
  };
  const block = (dialog: HTMLElement, name: string) =>
    within(within(dialog).getByRole("group", { name }));
  const submit = (dialog: HTMLElement) =>
    within(dialog).getByRole("button", { name: "Freigeben und Prüfung beenden" });

  it("shows who can ask which agent, and until when, in the organisation's zone", async () => {
    answers[PATH] = [NORA];
    show(<AgentReviewList />);
    expect(
      await screen.findByRole("heading", { name: "Agenten, die eine Entscheidung brauchen" }),
    ).toBeInTheDocument();
    const row = await screen.findByRole("listitem", { name: "Nora" });
    expect(row).toHaveTextContent("Billing, Odoo");
    expect(row).toHaveTextContent("Einkauf (3 von 5)");
    await waitFor(() => expect(row).toHaveTextContent("06.01.2027"));
  });

  it("is not there when no agent waits", async () => {
    answers[PATH] = [];
    show(<AgentReviewList />);
    await waitFor(() => expect(askedForRights()).toEqual([PATH]));
    await waitFor(() => expect(screen.queryByText("Wird geladen…")).toBeNull());
    expect(screen.queryByRole("heading")).toBeNull();
  });

  it("says when the list could not be loaded", async () => {
    answers[PATH] = refused(403, "forbidden");
    show(<AgentReviewList />);
    expect(await screen.findByRole("button", { name: "Erneut versuchen" })).toBeInTheDocument();
  });

  it("blocks after one question", async () => {
    answers[PATH] = [NORA];
    show(<AgentReviewList />);
    fireEvent.click(await screen.findByRole("button", { name: "Sperren" }));
    let dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent(
      "Personen von außen bekommen dann keine Daten aus Billing, Odoo.",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Abbrechen" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Sperren" }));
    dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Sperren" }));
    await waitFor(() => expect(post).toHaveBeenCalledWith(ENFORCE));
    expect(put).not.toHaveBeenCalled();
  });

  it("says before blocking that what is released already stays", async () => {
    const stored = structuredClone(NORA);
    stored.systems[1].release = {
      areas: ["sales"],
      departmentIds: ["d-sales"],
      conversations: true,
    };
    answers[PATH] = [stored];
    show(<AgentReviewList />);
    fireEvent.click(await screen.findByRole("button", { name: "Sperren" }));
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent("Schon freigegeben und weiter gültig");
    expect(dialog).toHaveTextContent("Odoo: Vertrieb für Einkauf, Personen von außen");
    expect(dialog).toHaveTextContent("Personen von außen bekommen dann keine Daten aus Billing.");
  });

  it("releases only with an area and somebody who gets it", async () => {
    answers[PATH] = [NORA];
    const dialog = await openDialog();
    const odoo = block(dialog, "Odoo");
    expect(submit(dialog)).toBeDisabled();
    fireEvent.click(odoo.getByRole("checkbox", { name: "Vertrieb" }));
    expect(submit(dialog)).toBeDisabled();
    expect(odoo.getByText("Wähle, wer die Daten bekommt.")).toBeInTheDocument();
    fireEvent.click(odoo.getByRole("checkbox", { name: /Einkauf/ }));
    expect(
      odoo.getByText("Wer in Einkauf Nora fragen kann, bekommt dann: Vertrieb in Odoo."),
    ).toBeVisible();
    // The other way round, in the other system, holds the whole back.
    fireEvent.click(block(dialog, "Billing").getByRole("checkbox", { name: /Einkauf/ }));
    expect(submit(dialog)).toBeDisabled();
    fireEvent.click(block(dialog, "Billing").getByRole("checkbox", { name: /Einkauf/ }));
    fireEvent.click(submit(dialog));
    await waitFor(() => expect(post).toHaveBeenCalledWith(ENFORCE));
    expect(put.mock.calls).toEqual([
      [
        "/data-rights/agents/a-nora/odoo",
        { areas: ["sales"], departmentIds: ["d-sales"], conversations: false },
      ],
    ]);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("offers live team departments only, and says who can ask today", async () => {
    answers[PATH] = [NORA];
    const odoo = block(await openDialog(), "Odoo");
    expect(odoo.getByRole("checkbox", { name: "Einkauf (3 von 5 können fragen)" })).toBeVisible();
    expect(odoo.getByRole("checkbox", { name: "Lager" })).toBeVisible();
    expect(odoo.queryByRole("checkbox", { name: /Privat|Archiv|Assistenz/ })).toBeNull();
  });

  it("warns that everybody who writes to the agent gets what outside people get", async () => {
    answers[PATH] = [NORA];
    const dialog = await openDialog();
    const billing = block(dialog, "Billing");
    expect(billing.queryByRole("alert")).toBeNull();
    fireEvent.click(billing.getByRole("checkbox", { name: /^Alles/ }));
    fireEvent.click(billing.getByRole("checkbox", { name: "Personen von außen" }));
    expect(billing.getByRole("alert")).toHaveTextContent(
      "Jeder, der Nora schreibt, bekommt diese Daten.",
    );
    fireEvent.click(submit(dialog));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("/data-rights/agents/a-nora/erp%2Flive", {
        areas: ["all"],
        departmentIds: [],
        conversations: true,
      }),
    );
  });

  it("starts with what is saved, and withdraws what is taken away", async () => {
    const stored = structuredClone(NORA);
    stored.systems[0].release = {
      areas: ["all"],
      departmentIds: ["d-sales"],
      conversations: false,
    };
    stored.systems[1].release = {
      areas: ["sales"],
      departmentIds: ["d-gone"],
      conversations: false,
    };
    answers[PATH] = [stored];
    const dialog = await openDialog();
    const billing = block(dialog, "Billing");
    expect(billing.getByRole("checkbox", { name: /^Alles/ })).toBeChecked();
    // A department nobody can name any more is not dropped without a word.
    expect(
      block(dialog, "Odoo").getByRole("checkbox", { name: "Eine andere Abteilung" }),
    ).toBeChecked();
    fireEvent.click(billing.getByRole("checkbox", { name: /^Alles/ }));
    fireEvent.click(billing.getByRole("checkbox", { name: /Einkauf/ }));
    fireEvent.click(submit(dialog));
    await waitFor(() => expect(post).toHaveBeenCalledWith(ENFORCE));
    expect(put.mock.calls).toEqual([
      [
        "/data-rights/agents/a-nora/erp%2Flive",
        { areas: [], departmentIds: [], conversations: false },
      ],
      [
        "/data-rights/agents/a-nora/odoo",
        { areas: ["sales"], departmentIds: ["d-gone"], conversations: false },
      ],
    ]);
  });

  it("does not end the review when a system was not saved, and names it", async () => {
    answers[PATH] = [NORA];
    put.mockImplementation((path: string) =>
      path.endsWith("/odoo") ? Promise.reject(refused(422, "unknown_area")) : Promise.resolve(),
    );
    const dialog = await openDialog();
    for (const [name, area] of [
      ["Billing", /^Alles/],
      ["Odoo", "Vertrieb"],
    ] as const) {
      fireEvent.click(block(dialog, name).getByRole("checkbox", { name: area }));
      fireEvent.click(block(dialog, name).getByRole("checkbox", { name: /Einkauf/ }));
    }
    fireEvent.click(submit(dialog));
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("Odoo");
    expect(alert).not.toHaveTextContent("Billing");
    expect(alert).not.toHaveTextContent("unknown_area");
    expect(put).toHaveBeenCalledTimes(2);
    expect(post).not.toHaveBeenCalled();
    // Billing was saved. Taking it back out before the next try withdraws it.
    put.mockReset().mockResolvedValue(undefined);
    fireEvent.click(block(dialog, "Billing").getByRole("checkbox", { name: /^Alles/ }));
    fireEvent.click(block(dialog, "Billing").getByRole("checkbox", { name: /Einkauf/ }));
    fireEvent.click(submit(dialog));
    await waitFor(() => expect(post).toHaveBeenCalledWith(ENFORCE));
    expect(put.mock.calls.map(([path, body]) => [path.split("/").at(-1), body.areas])).toEqual([
      ["erp%2Flive", []],
      ["odoo", ["sales"]],
    ]);
  });

  it("says that the releases are saved when only ending the review failed", async () => {
    answers[PATH] = [NORA];
    post.mockRejectedValue(new Error("down"));
    const dialog = await openDialog();
    fireEvent.click(block(dialog, "Billing").getByRole("checkbox", { name: /^Alles/ }));
    fireEvent.click(block(dialog, "Billing").getByRole("checkbox", { name: /Einkauf/ }));
    fireEvent.click(submit(dialog));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      /Die Freigaben sind gespeichert, aber die Prüfung läuft noch/,
    );
  });

  it("offers nothing under a name two systems have", async () => {
    const shared = structuredClone(NORA);
    shared.systems[1].nameShared = true;
    answers[PATH] = [shared];
    const dialog = await openDialog();
    const odoo = block(dialog, "Odoo");
    expect(odoo.queryByRole("checkbox")).toBeNull();
    expect(odoo.getByText(/Benenne zuerst eines davon um/)).toBeVisible();
  });
});

describe("without the permission", () => {
  it("shows none of it and asks for none of it", async () => {
    permissions = ["member:manage", "department:view"];
    show(
      <>
        <DepartmentAreasPanel departmentId="d-sales" />
        <MemberReachPanel memberId="m-1" name="Bea" />
        <AgentReviewList />
        <p>page</p>
      </>,
    );
    await waitFor(() => expect(asked()).toContain("/governance"));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(askedForRights()).toEqual([]);
    expect(screen.queryByRole("heading")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByText("page")).toBeInTheDocument();
  });
});

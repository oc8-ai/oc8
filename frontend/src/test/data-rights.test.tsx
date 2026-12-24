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
    Link: ({
      children,
      to,
      params = {},
      search = {},
    }: {
      children?: ReactNode;
      to: string;
      params?: Record<string, string>;
      search?: Record<string, string>;
    }) => {
      const path = to.replace(/\$(\w+)/g, (_, key: string) => params[key]);
      const query = new URLSearchParams(search).toString();
      return <a href={query ? `${path}?${query}` : path}>{children}</a>;
    },
  };
});

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }));
vi.mock("sonner", () => ({ toast }));

import { AgentReleasesPanel } from "@/components/data-rights/agent-releases-panel";
import { AgentReviewList } from "@/components/data-rights/agent-review-list";
import { DepartmentAreasPanel } from "@/components/data-rights/department-areas-panel";
import { MemberReachPanel } from "@/components/data-rights/member-reach-panel";
import { ApiError } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";
import type {
  DepartmentDataRights,
  MemberDataRights,
  AgentDataRights,
} from "@/lib/data-rights-api";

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

const NORA: AgentDataRights = {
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
  withoutDepartment: 0,
  outside: false,
  webhooks: [],
};
const AGENT = "/data-rights/agents/a-nora";
const NONE = { areas: [], departmentIds: [], conversations: false };
const seen = (release: object = NONE, inReview = true) => ({ ...NONE, ...release, inReview });
const HOOKS = [
  { id: "w-1", name: null, flow: null },
  { id: "w-2", name: "Formular", flow: { id: "f-1", name: "eingang" } },
];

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
  toast.success.mockReset();
  toast.error.mockReset();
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
    // One agent is what the list says of it, unless a test says otherwise.
    const answer =
      answers[path] ?? (path === AGENT ? (answers["/data-rights/review"] as [])?.[0] : undefined);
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

  it("saves against what the page showed, and stops when that is out of date", async () => {
    answers[PATH] = department(["contacts", "support"]);
    open();
    const odoo = await system("Odoo");
    // Somebody else withdrew the contacts since.
    answers[PATH] = department(["support"]);
    put.mockRejectedValue(refused(409, "changed"));
    fireEvent.click(odoo.getByRole("switch", { name: "Vertrieb" }));
    fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Jemand hat die Freigaben inzwischen geändert.",
    );
    expect(put.mock.calls).toEqual([
      [`${PATH}/odoo`, { areas: ["contacts", "support", "sales"], seen: ["contacts", "support"] }],
    ]);
    expect(odoo.getByRole("switch", { name: "Kontakte" })).not.toBeChecked();
    expect(odoo.getByRole("switch", { name: "Vertrieb" })).not.toBeChecked();
  });

  it("says that the switches may be out of date when reading them again failed", async () => {
    answers[PATH] = department(["contacts"]);
    open();
    const odoo = await system("Odoo");
    answers[PATH] = refused(403, "forbidden");
    fireEvent.click(odoo.getByRole("switch", { name: "Kontakte" }));
    expect(
      await screen.findByText("Das ließ sich nicht neu laden und ist vielleicht veraltet."),
    ).toBeInTheDocument();
    answers[PATH] = department();
    fireEvent.click(screen.getByRole("button", { name: "Erneut versuchen" }));
    await waitFor(() => expect(screen.queryByText(/vielleicht veraltet/)).toBeNull());
    expect(odoo.getByRole("switch", { name: "Kontakte" })).not.toBeChecked();
  });

  it("switches off without a question, and encodes the system's name", async () => {
    const all = department();
    all.systems[0].areas[0].released = true;
    answers[PATH] = all;
    open();
    fireEvent.click((await system("Billing")).getByRole("switch", { name: "Alles" }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(`${PATH}/erp%2Flive`, { areas: [], seen: ["all"] }),
    );
    expect(screen.queryByRole("alertdialog")).toBeNull();
  });

  it("locks a system whose name another one has, and says what to do", async () => {
    answers[PATH] = department([], true);
    open();
    const odoo = await system("Odoo");
    for (const one of odoo.getAllByRole("switch")) expect(one).toBeDisabled();
    expect(odoo.getByText(/Ist eines davon ein eigener Server, entferne ihn/)).toBeInTheDocument();
    expect(screen.queryByText(/[Bb]enenne/)).toBeNull();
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
      "Personen von außen, die oc8 als solche erkennt, bekommen dann keine Daten aus Billing, Odoo.",
    );
    expect(dialog).toHaveTextContent(
      "Zeitpläne und andere automatische Läufe gehen weiter wie bisher.",
    );
    expect(dialog).not.toHaveTextContent("Webhook");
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
    expect(dialog).toHaveTextContent("erkennt, bekommen dann keine Daten aus Billing.");
    // Read out with the question, not only shown.
    expect(dialog).toHaveAccessibleDescription(/Odoo: Vertrieb für Einkauf, Personen von außen/);
  });

  it("names the webhooks a decision does not reach, with the way to their switch", async () => {
    answers[PATH] = [{ ...NORA, webhooks: HOOKS }];
    show(<AgentReviewList />);
    const row = await screen.findByRole("listitem", { name: "Nora" });
    const linked = (inside: HTMLElement) =>
      within(inside)
        .getAllByRole("link", { name: /Webhook/ })
        .map((one) => [one.textContent, one.getAttribute("href")]);
    const ways = [
      ["Webhook des Agenten", "/agents/a-nora?tab=config&trigger=w-1"],
      ["Webhook „Formular“ des Flows eingang", "/flows/f-1/edit"],
    ];
    expect(linked(row)).toEqual(ways);
    fireEvent.click(screen.getByRole("button", { name: "Sperren" }));
    const question = await screen.findByRole("alertdialog");
    expect(linked(question)).toEqual(ways);
    expect(question).toHaveAccessibleDescription(
      /Über diese Webhooks antwortet Nora auch nach der Entscheidung mit allem/,
    );
    fireEvent.click(within(question).getByRole("button", { name: "Abbrechen" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Bewusst freigeben" }));
    const dialog = await screen.findByRole("dialog");
    expect(linked(dialog)).toEqual(ways);
    expect(dialog).toHaveTextContent("Zeitpläne und andere automatische Läufe gehen weiter");
  });

  it.each([
    [{ withoutDepartment: 2, outside: true }, "Personen ohne Abteilung (2), Personen von außen"],
    [{ outside: true }, "Personen von außen"],
    [{}, "Niemand in oc8"],
  ])("says who else can ask: %o", async (who, text) => {
    answers[PATH] = [{ ...NORA, departments: [], ...who }];
    show(<AgentReviewList />);
    expect(await screen.findByRole("listitem", { name: "Nora" })).toHaveTextContent(
      `Wer fragen kann: ${text}Ohne`,
    );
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
        { areas: ["sales"], departmentIds: ["d-sales"], conversations: false, seen: seen() },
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
      "Jeder, der Nora schreibt, kann alle diese Daten bekommen, nicht nur seine eigenen.",
    );
    fireEvent.click(submit(dialog));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("/data-rights/agents/a-nora/erp%2Flive", {
        areas: ["all"],
        departmentIds: [],
        conversations: true,
        seen: seen(),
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
    // Odoo was not touched, so it is not sent.
    expect(put.mock.calls).toEqual([
      [
        "/data-rights/agents/a-nora/erp%2Flive",
        { ...NONE, seen: seen({ areas: ["all"], departmentIds: ["d-sales"] }) },
      ],
    ]);
  });

  const withOdoo = (release: object) => {
    const found = structuredClone(NORA);
    found.systems[1].release = { ...NONE, ...release };
    return found;
  };
  const chooseBilling = (dialog: HTMLElement) => {
    const billing = block(dialog, "Billing");
    fireEvent.click(billing.getByRole("checkbox", { name: /^Alles/ }));
    fireEvent.click(billing.getByRole("checkbox", { name: /Einkauf/ }));
  };

  it.each([
    ["withdrew a release", { areas: ["sales"], departmentIds: ["d-sales"] }, {}],
    [
      "added an area",
      { areas: ["sales"], departmentIds: ["d-sales"] },
      { areas: ["sales", "contacts"], departmentIds: ["d-sales"] },
    ],
  ])("stops when somebody %s since, and shows how it is now", async (_what, before, now) => {
    answers[PATH] = [withOdoo(before)];
    const dialog = await openDialog();
    chooseBilling(dialog);
    answers[AGENT] = withOdoo(now);
    fireEvent.click(submit(dialog));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Jemand hat die Freigaben inzwischen geändert. Hier steht der jetzige Stand. Gespeichert wurde nichts.",
    );
    expect(put).not.toHaveBeenCalled();
    expect(post).not.toHaveBeenCalled();
    const areas = "areas" in now ? now.areas : [];
    const odoo = block(dialog, "Odoo");
    const box = (name: string) => odoo.getByRole<HTMLInputElement>("checkbox", { name });
    expect(box("Vertrieb").checked).toBe(areas.includes("sales"));
    expect(box("Kontakte").checked).toBe(areas.includes("contacts"));
    expect(block(dialog, "Billing").getByRole("checkbox", { name: /^Alles/ })).not.toBeChecked();
    // From here it works again, against the new state.
    chooseBilling(dialog);
    fireEvent.click(submit(dialog));
    await waitFor(() => expect(post).toHaveBeenCalledWith(ENFORCE));
    expect(put.mock.calls.map(([path]) => path)).toEqual([`${AGENT}/erp%2Flive`]);
  });

  it("stops at the system the server says has changed", async () => {
    answers[PATH] = [NORA];
    const dialog = await openDialog();
    chooseBilling(dialog);
    fireEvent.click(block(dialog, "Odoo").getByRole("checkbox", { name: "Vertrieb" }));
    fireEvent.click(block(dialog, "Odoo").getByRole("checkbox", { name: /Einkauf/ }));
    put.mockImplementation(() => {
      answers[AGENT] = withOdoo({ areas: ["contacts"], departmentIds: ["d-stock"] });
      return Promise.reject(refused(409, "changed"));
    });
    fireEvent.click(submit(dialog));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/inzwischen geändert/);
    expect(put).toHaveBeenCalledTimes(1);
    expect(post).not.toHaveBeenCalled();
    expect(block(dialog, "Odoo").getByRole("checkbox", { name: "Kontakte" })).toBeChecked();
  });

  it.each([
    ["before anything was sent", true],
    ["as the server says", false],
  ])("stops when the review has ended meanwhile, %s", async (_when, early) => {
    answers[PATH] = [NORA];
    const dialog = await openDialog();
    chooseBilling(dialog);
    const ended = { ...NORA, reviewUntil: null };
    if (early) answers[AGENT] = ended;
    put.mockImplementation(() => {
      answers[AGENT] = ended;
      return Promise.reject(refused(409, "review_ended"));
    });
    fireEvent.click(submit(dialog));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Die Prüfung von Nora ist inzwischen beendet. Hier steht der jetzige Stand. Gespeichert wurde nichts.",
    );
    expect(put).toHaveBeenCalledTimes(early ? 0 : 1);
    expect(post).not.toHaveBeenCalled();
    // What is left to do is to save, not to end a review.
    expect(within(dialog).getByRole("button", { name: "Speichern" })).toBeDisabled();
    put.mockReset().mockResolvedValue(undefined);
    chooseBilling(dialog);
    fireEvent.click(within(dialog).getByRole("button", { name: "Speichern" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(put.mock.calls[0][1].seen).toEqual(seen(NONE, false));
    expect(post).not.toHaveBeenCalled();
  });

  it.each([
    ["before anything was sent", true],
    ["as the server says", false],
  ])("still says so when the agent was the last one waiting, %s", async (_when, early) => {
    answers[PATH] = [NORA];
    const dialog = await openDialog();
    chooseBilling(dialog);
    const end = () => {
      answers[AGENT] = { ...NORA, reviewUntil: null };
      answers[PATH] = [];
    };
    if (early) end();
    put.mockImplementation(() => {
      end();
      return Promise.reject(refused(409, "review_ended"));
    });
    fireEvent.click(submit(dialog));
    await waitFor(() =>
      expect(screen.queryByRole("listitem", { name: "Nora", hidden: true })).toBeNull(),
    );
    const open = screen.getByRole("dialog");
    expect(within(open).getByRole("alert")).toHaveTextContent(
      "Die Prüfung von Nora ist inzwischen beendet. Hier steht der jetzige Stand. Gespeichert wurde nichts.",
    );
    expect(post).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();
    // And from there it can still be saved.
    put.mockReset().mockResolvedValue(undefined);
    chooseBilling(open);
    fireEvent.click(within(open).getByRole("button", { name: "Speichern" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(toast.success).toHaveBeenCalledWith("Freigaben für Nora gespeichert");
  });

  it.each(["Sperren", "Bewusst freigeben"])(
    "confirms the decision about the last agent waiting: %s",
    async (decision) => {
      answers[PATH] = [NORA];
      post.mockImplementation(() => {
        answers[PATH] = [];
        return Promise.resolve();
      });
      if (decision === "Sperren") {
        show(<AgentReviewList />);
        fireEvent.click(await screen.findByRole("button", { name: decision }));
        const question = await screen.findByRole("alertdialog");
        fireEvent.click(within(question).getByRole("button", { name: decision }));
      } else {
        const dialog = await openDialog();
        chooseBilling(dialog);
        fireEvent.click(submit(dialog));
      }
      await waitFor(() =>
        expect(toast.success).toHaveBeenCalledWith(
          decision === "Sperren" ? "Nora ist gesperrt" : "Freigaben für Nora gespeichert",
        ),
      );
      expect(screen.queryByRole("dialog")).toBeNull();
    },
  );

  it("saves nothing when the present state cannot be read", async () => {
    answers[PATH] = [NORA];
    const dialog = await openDialog();
    chooseBilling(dialog);
    answers[AGENT] = refused(403, "forbidden");
    fireEvent.click(submit(dialog));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/Gespeichert wurde nichts/);
    expect(put).not.toHaveBeenCalled();
    expect(post).not.toHaveBeenCalled();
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
    expect(alert).toHaveTextContent("deshalb läuft die Prüfung weiter. Nicht gespeichert:Odoo");
    expect(alert).not.toHaveTextContent("Billing");
    expect(alert).not.toHaveTextContent("unknown_area");
    expect(put).toHaveBeenCalledTimes(2);
    expect(post).not.toHaveBeenCalled();
    // Billing was saved. Taking it back out before the next try withdraws it.
    put.mockReset().mockResolvedValue(undefined);
    const saved = structuredClone(NORA);
    saved.systems[0].release = { ...NONE, areas: ["all"], departmentIds: ["d-sales"] };
    answers[AGENT] = saved;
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
    expect(odoo.getByText(/Ist eines davon ein eigener Server, entferne ihn/)).toBeVisible();
    expect(
      odoo.getByText(
        /Ist die Prüfung beendet, bekommt aus diesem System jeder, der Nora fragt, nur, was der eigene Login zeigt/,
      ),
    ).toBeVisible();
  });
});

describe("an agent's releases on its own page", () => {
  const open = () => show(<AgentReleasesPanel agentId="a-nora" />);
  const heading = "Freigaben dieses Agenten";
  const over = () => {
    const found = structuredClone({ ...NORA, reviewUntil: null });
    found.systems[1].release = {
      areas: ["sales"],
      departmentIds: ["d-sales", "d-stock"],
      conversations: true,
    };
    return found;
  };

  it("shows which areas of which system it gives to whom", async () => {
    answers[AGENT] = over();
    open();
    expect(await screen.findByRole("heading", { name: heading })).toBeInTheDocument();
    expect(await screen.findByText("Einkauf, Lager, Personen von außen")).toBeInTheDocument();
    const odoo = screen.getByRole("listitem", { name: "Odoo" });
    expect(odoo).toHaveTextContent("Vertrieb für Einkauf, Lager, Personen von außen");
    expect(screen.getByRole("listitem", { name: "Billing" })).toHaveTextContent(
      "Nichts freigegeben",
    );
    expect(screen.queryByText(/Prüfung/)).toBeNull();
  });

  it("changes and withdraws them without a review", async () => {
    answers[AGENT] = over();
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Freigaben ändern" }));
    const dialog = await screen.findByRole("dialog");
    const save = within(dialog).getByRole("button", { name: "Speichern" });
    expect(save).toBeDisabled();
    const odoo = within(within(dialog).getByRole("group", { name: "Odoo" }));
    fireEvent.click(odoo.getByRole("button", { name: "Zurücknehmen" }));
    fireEvent.click(save);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(put.mock.calls).toEqual([
      [`${AGENT}/odoo`, { ...NONE, seen: seen(over().systems[1].release, false) }],
    ]);
    expect(post).not.toHaveBeenCalled();
  });

  it("keeps the dialog and its message when the agent reaches nothing any more", async () => {
    answers[AGENT] = over();
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Freigaben ändern" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Zurücknehmen" }));
    answers[AGENT] = { ...over(), systems: [] };
    fireEvent.click(within(dialog).getByRole("button", { name: "Speichern" }));
    await waitFor(() => expect(screen.queryByText(heading)).toBeNull());
    expect(within(screen.getByRole("dialog")).getByRole("alert")).toHaveTextContent(
      "Jemand hat die Freigaben inzwischen geändert.",
    );
  });

  it("says of a shared name only what holds without a review", async () => {
    const found = over();
    found.systems[1].nameShared = true;
    answers[AGENT] = found;
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Freigaben ändern" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Wer Nora fragt, bekommt aus diesem System nur, was der eigene Login zeigt.",
    );
    expect(dialog).not.toHaveTextContent("Prüfung");
    // The simple way first, the other one with what it costs.
    expect(dialog).toHaveTextContent(
      /Ist eines davon ein eigener Server, entferne ihn und richte ihn unter einem anderen Namen neu ein\. Kommen beide aus Capas, .*Kein Agent kann diese Capa dann noch nutzen.*geht verloren.*nicht wieder einschalten/,
    );
  });

  it("speaks of no decision about a webhook when none is open", async () => {
    answers[AGENT] = { ...over(), webhooks: HOOKS };
    open();
    const line = await screen.findByText(/Über diese Webhooks antwortet Nora/);
    expect(line).toHaveTextContent(
      "antwortet Nora mit allem, was er erreicht, egal was freigegeben ist.",
    );
    expect(line).not.toHaveTextContent("Entscheidung");
  });

  it("leaves a running review running, and says what that means", async () => {
    answers[AGENT] = NORA;
    open();
    expect(await screen.findByText(/Die Prüfung läuft noch bis/)).toHaveTextContent(
      /bekommt jeder, der Nora fragen darf, alles/,
    );
    fireEvent.click(screen.getByRole("button", { name: "Freigaben ändern" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Die Prüfung läuft danach weiter.");
    const billing = within(within(dialog).getByRole("group", { name: "Billing" }));
    fireEvent.click(billing.getByRole("checkbox", { name: /^Alles/ }));
    fireEvent.click(billing.getByRole("checkbox", { name: /Einkauf/ }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Speichern" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(put).toHaveBeenCalledTimes(1);
    expect(post).not.toHaveBeenCalled();
  });

  it.each([
    ["it reaches no data system", { ...NORA, systems: [] }],
    ["it is somebody's own", refused(404, "unknown_agent")],
  ])("is not there when %s", async (_why, answer) => {
    answers[AGENT] = answer;
    open();
    await waitFor(() => expect(askedForRights()).toEqual([AGENT]));
    await waitFor(() => expect(screen.queryByText("Wird geladen…")).toBeNull());
    expect(screen.queryByRole("heading")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("says when it could not be loaded", async () => {
    answers[AGENT] = refused(403, "forbidden");
    open();
    expect(await screen.findByRole("button", { name: "Erneut versuchen" })).toBeInTheDocument();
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
        <AgentReleasesPanel agentId="a-nora" />
        <p>page</p>
      </>,
    );
    await waitFor(() => expect(asked()).toContain("/governance"));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(asked().filter((path) => path !== "/governance")).toEqual([]);
    expect(screen.queryByRole("heading")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByText("page")).toBeInTheDocument();
  });
});

// Every page of the sidebar at phone width (390 x 844): its title shows and
// nothing makes the page scroll sideways. A run opened from a link takes the
// whole screen on a phone, with a way back to the list; an approval holding
// a call with a long tool name and a mail body wraps instead of overflowing.
import {
  COPILOT_AGENT_ID,
  defaultFixtures,
  expect,
  scrollsSideways,
  signedInWithMockApi,
  test,
} from "./mobile-harness";
import type { Fixture } from "./mobile-harness";
import { PAGES } from "./mobile-pages.routes";

const AGENT_ID = "00000000-0000-4000-8000-0000000000d1";
const DEPARTMENT_ID = "00000000-0000-4000-8000-0000000000e1";
const RUN_ID = "00000000-0000-4000-8000-0000000000f1";
const APPROVAL_ID = "00000000-0000-4000-8000-0000000000f2";
const MINUTES_AGO = new Date(Date.now() - 12 * 60_000).toISOString();

/** Long enough to overflow 390 px if a row does not wrap or truncate it. */
const LONG = "Eingangsrechnungen-der-Gartenbau-Beispiel-GmbH-pruefen-und-verbuchen";

// Every right the sidebar asks for (app-shell.tsx `nav`), so every page shows.
const PERMISSIONS = [
  "department:view",
  "copilot:use",
  "agent:view",
  "agent:manage",
  "skill:view",
  "handoff:view",
  "flow:view",
  "integration:view",
  "knowledge:view",
  "run:view",
  "budget:view",
  "statistics:view",
  "member:view",
  "member:manage",
  "model:view",
  "connection:own",
  "audit:view",
  "settings:view",
  "approval:view",
  "approval:decide",
  "role:view",
  "plugin:manage",
  "world:view",
];

/** Every kind there is: the row of chips at its longest. */
const WORLD_KINDS = [
  "appointment",
  "company",
  "deal",
  "document",
  "invoice",
  "order",
  "person",
  "product",
  "project",
  "task",
  "ticket",
];

/** A thing with a long name, joined of three records, with something in every section. */
const WORLD_CARD = {
  refId: "00000000-0000-4000-8000-0000000000f1",
  system: "warenwirtschaft",
  record: "7",
  url: "https://erp.example.com/7",
  kind: "company",
  name: LONG,
  status: "a",
  statusLabel: LONG,
  statusLabelTranslations: {},
  isOpen: true,
  archived: true,
  dueOn: "2026-12-31",
  changedAt: MINUTES_AGO,
};
const WORLD_THING = {
  refId: WORLD_CARD.refId,
  kind: "company",
  name: LONG,
  roles: ["customer"],
  records: [1, 2, 3].map((n) => ({
    ...WORLD_CARD,
    refId: WORLD_CARD.refId.replace(/1$/, String(n)),
    url: n === 1 ? WORLD_CARD.url : null,
    createdAt: null,
    facts: [
      {
        key: "web",
        label: "Web address",
        labelTranslations: {},
        type: "text",
        value: `https://example.com/${"x".repeat(80)}`,
        valueLabel: null,
        valueLabelTranslations: {},
        currency: null,
      },
    ],
  })),
  links: ["person", "invoice"].map((kind, n) => ({
    kind: "belongs_to",
    outward: false,
    record: { ...WORLD_CARD, kind, refId: WORLD_CARD.refId.replace(/1$/, String(n + 4)) },
  })),
  moreOf: ["invoice"],
  linkCursors: {},
  history: [
    {
      record: WORLD_CARD,
      what: "approved",
      at: MINUTES_AGO,
      byAgent: true,
      agent: LONG,
      person: "Anna",
      reason: LONG,
      outcome: "not_done",
      field: null,
      fieldLabel: null,
      fieldLabelTranslations: {},
      old: null,
      oldLabel: null,
      oldLabelTranslations: {},
      new: null,
      newLabel: null,
      newLabelTranslations: {},
    },
  ],
  moreHistory: false,
  historyCursor: null,
  open: [{ ...WORLD_CARD, kind: "ticket" }],
  moreOpen: true,
  waiting: [
    {
      approvalId: WORLD_CARD.refId,
      agentId: WORLD_CARD.refId,
      agentName: LONG,
      asks: "change",
      tool: "write_record",
      system: "warenwirtschaft",
      since: MINUTES_AGO,
    },
  ],
  moreWaiting: true,
  notes: [false, true].map((byAgent, n) => ({
    id: WORLD_CARD.refId.replace(/1$/, String(n)),
    refId: WORLD_CARD.refId,
    text: `${LONG} ${"x".repeat(80)}`,
    at: MINUTES_AGO,
    byAgent,
    person: byAgent ? null : LONG,
    agent: byAgent ? LONG : null,
    mine: false,
    mayDelete: true,
  })),
  moreNotes: true,
  corrections: [{ refId: WORLD_CARD.refId, other: WORLD_CARD, verdict: "different" }],
  suggestions: [{ a: WORLD_CARD, b: WORLD_CARD, reason: "vat" }],
  silent: ["zeiterfassung"],
  byOwnLogin: true,
};

const page = <T>(items: T[]) => ({ items, totalCount: items.length });

const AGENT = {
  id: AGENT_ID,
  name: `Buchhaltung ${LONG}`,
  role: "Prüft Eingangsrechnungen",
  llm: "claude-sonnet",
  provider: "Claude",
  status: "running",
  tools: ["odoo.account_move_search_read_with_a_very_long_tool_name"],
  lastAction: LONG,
  lastRun: "vor 12 Minuten",
  tasksToday: 3,
  guardrails: [],
  schedule: "",
  avatarColor: "indigo",
  departmentId: DEPARTMENT_ID,
};

const DEPARTMENT = {
  id: DEPARTMENT_ID,
  name: "Finanzen",
  icon: "wallet",
  goal: LONG,
  okr: "",
  kpiLabel: "Rechnungen",
  kpiValue: "42",
  activity: 40,
  accent: "220",
  promptCachingEnabled: false,
  kind: "standard",
};

/** A held mail with a long tool name, recipient and body: the card that
 *  must wrap on a phone. */
const APPROVAL = {
  id: APPROVAL_ID,
  agentId: AGENT_ID,
  agentName: AGENT.name,
  title: `Mail senden: ${LONG}`,
  detail: "Die Regel verlangt eine Freigabe für ausgehende Mails.",
  amount: null,
  time: "",
  status: "pending",
  actionType: "tool_call",
  departmentId: DEPARTMENT_ID,
  departmentName: "Finanzen",
  createdAt: MINUTES_AGO,
  runId: RUN_ID,
  toolName: "odoo_mail_compose_message_send_mail_with_a_very_long_tool_name",
  toolArguments: {
    to: `buchhaltung-${LONG.toLowerCase()}@example.com`,
    subject: `Rückfrage zu ${LONG}`,
    body: `Hallo,\n\nbitte prüft https://example.com/${"ein-sehr-langer-pfad-".repeat(8)}ende und meldet euch.\n\n${LONG}${LONG}`,
  },
  reasonContext: null,
};

const ACTIVITY = {
  id: "act-1",
  agentId: AGENT_ID,
  status: "warning",
  message: LONG,
  time: "12:04",
  detail: LONG,
};

const RUN = {
  id: RUN_ID,
  agentId: AGENT_ID,
  state: "done",
  output: `Erledigt: ${LONG}\n\nQuelle: https://example.com/${"ein-sehr-langer-pfad-".repeat(8)}ende`,
  steps: 2,
  toolCalls: [],
};

/** The shell's own reads on every page, and what each page needs to show its
 *  content instead of a "could not load" state. Empty lists where a page has
 *  a real empty state; one row where a row's layout is what could overflow. */
function pageFixtures(): Record<string, Fixture> {
  const governance = defaultFixtures()["/governance"] as Record<string, unknown>;
  return {
    "/governance": { ...governance, permissions: PERMISSIONS, callerPermissions: PERMISSIONS },
    "/i18n/core": { locales: [] },
    "/agents": page([AGENT]),
    "/agents/*": AGENT,
    "/departments": page([DEPARTMENT]),
    "/integrations": [],
    "/knowledge/bases": page([]),
    "/activity": [ACTIVITY],
    "/runs/*": RUN,
    "/world/state": {
      on: true,
      mayCorrect: true,
      kinds: WORLD_KINDS,
      openKinds: WORLD_KINDS,
      directory: true,
    },
    "/directory": {
      items: [{ id: "d1", name: LONG, department: LONG, jobTitle: LONG }],
      cursor: null,
    },
    "/directory/settings": {
      enabled: true,
      source: { state: "needs_consent", readAt: MINUTES_AGO, people: 120, found: null },
    },
    "/directory/entries": {
      items: [
        {
          id: "d1",
          name: LONG,
          department: LONG,
          jobTitle: LONG,
          hidden: true,
          source: "hand",
        },
      ],
      cursor: null,
    },
    "/world/things": {
      hits: [
        {
          record: {
            refId: "00000000-0000-4000-8000-0000000000f1",
            system: "warenwirtschaft",
            record: "7",
            url: null,
            kind: "company",
            name: LONG,
            status: null,
            statusLabel: null,
            statusLabelTranslations: {},
            isOpen: null,
            archived: true,
            dueOn: null,
            changedAt: MINUTES_AGO,
          },
          systems: ["warenwirtschaft", `kundendienst_${"x".repeat(60)}`],
        },
      ],
      cursor: "c1",
      more: true,
      silent: ["zeiterfassung"],
      byOwnLogin: true,
    },
    "/world/things/*": WORLD_THING,
    "/world/things/*/queries": {
      queries: [1, 2].map((n) => ({
        key: `q${n}`,
        label: LONG,
        labelTranslations: {},
        kind: "invoice",
      })),
      silent: [],
      byOwnLogin: false,
    },
    "/notifications/unread-count": { count: 0 },
    "/notifications": { items: [], totalCount: 0, nextCursor: null },
    "/assistant": { agentId: COPILOT_AGENT_ID },
    "/approvals": (url: URL) => (url.searchParams.get("status") === "pending" ? [APPROVAL] : []),
    "/clarifications": [],
    "/settings/organization": {
      id: "00000000-0000-4000-8000-000000000001",
      name: "Gartenbau Beispiel GmbH",
      slug: "gartenbau",
      tier: "team",
      region: "eu",
      timezone: "Europe/Berlin",
    },
    "/dashboard/layout": null,
    "/skills": page([]),
    "/handoff-types": [],
    "/handoffs": [],
    "/flows": [],
    "/flow-runs": [],
    "/capas/available": page([]),
    "/mcp/connections": [],
    "/knowledge/connectors": [],
    "/knowledge/sources": page([]),
    "/secrets": [],
    "/model-cost-reconciliation": [],
    "/usage": [],
    "/kpis": {
      runCount: 0,
      totalDurationMs: null,
      executionDurationMs: null,
      approvalWaitMs: null,
      responseTimeMs: null,
      avgToolCallDurationMs: null,
    },
    "/stats/feedback": [],
    "/roles": [
      {
        id: null,
        name: "org_admin",
        description: "Darf alles in dieser Organisation.",
        kind: "builtin",
        builtin: true,
        canEdit: false,
        holderCount: 1,
        permissions: PERMISSIONS,
      },
    ],
    "/members": page([
      {
        id: "00000000-0000-4000-8000-000000000002",
        subject: "e2e-user",
        email: `${LONG.toLowerCase()}@example.com`,
        displayName: "E2E",
        roleId: null,
        roleName: "org_admin",
        allDepartments: true,
        firstSeenAt: MINUTES_AGO,
        seats: [],
      },
    ]),
    "/model-prices/policy": { readOnly: true },
    "/model-prices": [],
    "/models": [],
    "/models/providers": [],
    "/connections/integrations": [],
    "/connections/mine": [],
    "/connections/members": [],
    "/credential-types": [],
    "/credentials": [],
    "/trigger-events": [],
    "/audit/integrity": {
      status: "ok",
      verifiedThroughSeq: 1,
      headHash: "a".repeat(64),
      verifiedAt: MINUTES_AGO,
      brokenAtSeq: null,
      breakKind: null,
      missingCount: null,
      firstBreakAt: null,
      eventCount: 1,
    },
    "/audit": {
      events: [
        {
          id: "audit-1",
          seq: 1,
          ts: MINUTES_AGO,
          actorType: "member",
          actorId: "00000000-0000-4000-8000-000000000002",
          category: "governance",
          action: "role.assigned",
          resource: { type: "member", id: "00000000-0000-4000-8000-000000000002" },
          decision: "allow",
          reason: LONG,
          responsibleType: null,
          responsibleId: null,
          hash: "a".repeat(64),
          prevHash: "0".repeat(64),
        },
      ],
      nextBeforeSeq: null,
    },
    "/settings/organization/two-factor": {
      requirement: "optional",
      methods: ["totp"],
      graceDays: 7,
      emailAvailable: false,
      passkeyAvailable: true,
    },
    "/settings/copilot": { maxActiveFollowups: 5 },
    "/settings/copilot/skills": [],
    "/settings/copilot/personal-skills": [],
    "/settings/previews": { runScripts: false },
    "/settings/web-search": {
      provider: null,
      baseUrl: null,
      hasKey: false,
      source: null,
      platformAvailable: false,
    },
    "/settings/speech": {
      speechToTextModelId: null,
      textToSpeechModelId: null,
      dailyTranscriptionMinutes: 0,
      dailyReadAloudCharacters: 0,
    },
    "/settings/personal-departments": { enabled: false, maxAgents: 3 },
    "/personal-departments/default-budget": { softLimitTokens: null, hardLimitTokens: null },
  };
}

for (const [path, title] of PAGES) {
  test(`${path} fits the phone`, async ({ page: tab }) => {
    await signedInWithMockApi(tab, pageFixtures());
    await tab.goto(path);
    await expect(tab.getByRole("heading", { level: 1, name: title, exact: true })).toBeVisible();
    // Let the page's reads land: an overflow is in the content, not the skeleton.
    await tab.waitForLoadState("networkidle");
    expect(await overflowing(tab)).toEqual([]);
  });
}

test("managing who's who fits the phone, and so does typing an entry", async ({ page: tab }) => {
  await signedInWithMockApi(tab, pageFixtures());
  await tab.goto("/directory");
  await tab.getByRole("tab", { name: "Manage" }).click();
  await expect(tab.getByText("User.Read.All").first()).toBeVisible();
  await expect(tab.getByRole("listitem").first()).toBeVisible();
  expect(await overflowing(tab)).toEqual([]);
  await tab.getByRole("button", { name: "Add somebody" }).click();
  const dialog = tab.getByRole("dialog");
  await expect(dialog.getByRole("button", { name: "Save" })).toBeInViewport();
  expect(await dialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
});

test("the page of a thing in the company overview fits the phone", async ({ page: tab }) => {
  await signedInWithMockApi(tab, pageFixtures());
  await tab.goto(`/overview/${WORLD_THING.refId}`);
  await expect(tab.getByRole("heading", { level: 2, name: LONG })).toBeVisible();
  await expect(tab.getByRole("region", { name: "Corrected by hand" })).toBeVisible();
  await tab.waitForLoadState("networkidle");
  expect(await overflowing(tab)).toEqual([]);
});

const HOUR = 60 * 60_000;
/** Two long chats: one with a topic, one that goes by its 250 people. */
const OWN_CHATS = [LONG.repeat(4), ""].map((title, n) => ({
  id: `chat-${n}`,
  kind: "chat",
  title,
  startsAt: MINUTES_AGO,
  endsAt: null,
  allDay: false,
  place: null,
  outgoing: false,
  url: n === 0 ? null : "https://teams.microsoft.com/l/chat/1",
  account: "anna@acme.de",
  people: Array.from({ length: 250 }, (_, m) => ({
    name: m === 1 ? null : `${LONG} ${m}`,
    mail: `${LONG}-${m}@example.com`,
    role: "with",
  })),
  things: [],
}));

/** Somebody's own appointments and mails, with words that do not fit a line. */
const OWN_ENTRIES = [2, 26, -30].map((hours, n) => ({
  id: `own-${n}`,
  kind: hours < 0 ? "mail" : "appointment",
  title: n === 1 ? "Site visit" : LONG,
  startsAt: new Date(Date.now() + hours * HOUR).toISOString(),
  endsAt: hours < 0 ? null : new Date(Date.now() + (hours + 1) * HOUR).toISOString(),
  allDay: false,
  place: n === 1 ? "Berlin" : `https://meet.example.com/${"x".repeat(80)}`,
  outgoing: false,
  url: "https://outlook.office.com/calendar/item",
  account: "anna@acme.de",
  people: [
    { name: null, mail: `${LONG}@example.com`, role: hours < 0 ? "from" : "with" },
    { name: "Vera Sommer", mail: "vera@solar.de", role: hours < 0 ? "to" : "with" },
  ],
  things: [{ refId: WORLD_THING.refId, name: LONG, kind: "company" }],
}));

const ownFixtures = (): Record<string, Fixture> => ({
  ...pageFixtures(),
  "/world/state": {
    on: true,
    own: true,
    mayCorrect: true,
    kinds: WORLD_KINDS,
    openKinds: WORLD_KINDS,
    directory: true,
  },
  "/world/own/sources": (["offered", "live", "paused", "live", "offered"] as const).map(
    (state, n) => ({
      id: `source-${n}`,
      feed: n > 2 ? "teams" : n === 1 ? "mail" : "calendar",
      account: n === 0 ? `${LONG}@example.com` : "anna@acme.de",
      state,
      problem: state === "paused" ? "login_refused" : n === 4 ? "scope_missing" : null,
      connectionId: "c1",
      integration: "microsoft365",
      readAt: new Date(Date.now() - 26 * HOUR).toISOString(),
    }),
  ),
  "/world/own/look": null,
  "/world/notes/mine": {
    notes: [WORLD_CARD, null].map((thing, n) => ({
      id: `00000000-0000-4000-8000-00000000080${n}`,
      text: LONG,
      sharedFrom: "mail",
      createdAt: MINUTES_AGO,
      thing,
    })),
    cursor: null,
  },
  "/world/own/entries": (url: URL) => ({
    entries: [...OWN_ENTRIES, ...OWN_CHATS].filter(({ kind }) => {
      const asked = url.searchParams.get("kind");
      return asked === null ? kind !== "appointment" : kind === asked;
    }),
    cursor: null,
  }),
});

for (const [path, name] of [
  ["/overview?tab=mine", "Latest mails"],
  ["/overview?tab=mine", "Chats"],
  [`/overview/${WORLD_THING.refId}`, "Only you see this"],
  ["/connections", "Your calendar, mails and chats"],
] as const) {
  test(`what is somebody's own at ${path.split("/")[1]} fits the phone: ${name}`, async ({
    page: tab,
  }) => {
    await signedInWithMockApi(tab, ownFixtures());
    await tab.goto(path);
    const own = tab.getByRole("region", { name });
    await expect(own.getByRole("listitem").first()).toBeVisible();
    await tab.waitForLoadState("networkidle");
    expect(await overflowing(tab)).toEqual([]);
  });
}

test("sharing a sentence out of a mail fits the phone, also while an entry is searched for", async ({
  page: tab,
}) => {
  await signedInWithMockApi(tab, ownFixtures());
  await tab.goto("/overview?tab=mine");
  const mails = tab.getByRole("region", { name: "Latest mails" });
  const mine = tab.getByRole("region", { name: "What you have shared" });
  await expect(mine.getByRole("button", { name: "Take back" })).toHaveCount(2);
  expect(await overflowing(tab)).toEqual([]);
  await mails.getByRole("button", { name: "Share" }).first().click();
  const dialog = tab.getByRole("dialog");
  await dialog.getByRole("textbox", { name: "Your sentence" }).fill(LONG);
  await dialog.getByText("More on this").click();
  await dialog.getByRole("button", { name: "Share", exact: true }).scrollIntoViewIfNeeded();
  await expect(dialog.getByRole("button", { name: "Share", exact: true })).toBeInViewport();
  const tooWide = () => dialog.evaluate((el) => el.scrollWidth - el.clientWidth);
  expect(await tooWide()).toBeLessThanOrEqual(0);
  await dialog.getByRole("button", { name: "Choose another entry" }).click();
  await expect(dialog.getByRole("searchbox")).toBeVisible();
  expect(await tooWide()).toBeLessThanOrEqual(0);
  expect(await overflowing(tab)).toEqual([]);
});

/** As long as the word of a system for its kind can be. */
const LONG_KIND = "maintenance_agreement_for_pumps";
const WATCHES = [
  { on: { kind: "thing", record: WORLD_CARD, listKind: null }, state: "on", name: LONG },
  { on: { kind: "list", record: null, listKind: "ticket" }, state: "on", name: null },
  { on: { kind: "thing", record: null, listKind: null }, state: "nothing_found", name: null },
].map((one, n) => ({
  ...one,
  id: `00000000-0000-4000-8000-00000000090${n}`,
  events: ["created", "status_changed"].map((what) => ({ kind: "ticket", what })),
  openOnly: n === 1,
  link: { kind: "deal", open: true },
  ownLogin: n === 0,
  newSince: n === 0 ? MINUTES_AGO : null,
  agent: n === 1 ? { id: AGENT_ID, name: LONG } : null,
  agentFinds: n === 1 ? false : null,
  ownLoginRefused: n === 0,
  agentRests: n === 1 ? "not_allowed" : null,
}));
const mayStart = (): Record<string, Fixture> => {
  const permissions = [...PERMISSIONS, "run:start"];
  return {
    ...pageFixtures(),
    "/governance": {
      ...(pageFixtures()["/governance"] as Record<string, unknown>),
      permissions,
      callerPermissions: permissions,
    },
  };
};

test("making a watch at an entry fits the phone, and its button can be reached", async ({
  page: tab,
}) => {
  await signedInWithMockApi(tab, {
    ...mayStart(),
    "/agents/startable": [
      {
        id: AGENT_ID,
        name: LONG,
        roleTitle: LONG,
        status: "active",
        departmentId: DEPARTMENT_ID,
        departmentName: LONG,
        byWatch: true,
      },
    ],
    "/world/watches/choices": {
      events: [
        { kind: "ticket", what: ["created", "status_changed"] },
        { kind: LONG_KIND, what: ["created", "status_changed", "closed"] },
      ],
      links: [
        { kind: "company", hasOpen: false },
        { kind: LONG_KIND, hasOpen: true },
      ],
    },
  });
  await tab.goto(`/overview/${WORLD_THING.refId}`);
  await tab.getByRole("button", { name: "Watch", exact: true }).click();
  const dialog = tab.getByRole("dialog");
  await dialog.getByRole("checkbox", { name: "a new support ticket is added" }).check();
  await dialog.getByRole("radio", { name: "start an agent" }).check();
  await dialog.getByRole("textbox", { name: "What is to be done?" }).fill(LONG);
  await dialog.getByRole("button", { name: "Start watching" }).scrollIntoViewIfNeeded();
  await expect(dialog.getByRole("button", { name: "Start watching" })).toBeInViewport();
  expect(await dialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
  expect(await overflowing(tab)).toEqual([]);
});

test("somebody's watches fit the phone", async ({ page: tab }) => {
  await signedInWithMockApi(tab, {
    ...pageFixtures(),
    "/world/watches": WATCHES,
    "/world/watches/*/news": {
      lines: WORLD_THING.history,
      cursor: "c1",
      silent: [LONG],
      byOwnLogin: true,
    },
  });
  await tab.goto(`/overview?watch=${WATCHES[0].id}`);
  const watches = tab.getByRole("region", { name: "My watches" });
  await expect(watches.getByRole("button", { name: "Load more" })).toBeVisible();
  expect(await overflowing(tab)).toEqual([]);
});

/** What a system answers live: more columns than fit, with long values. */
const WIDE_ANSWER = {
  system: "warenwirtschaft",
  kind: "invoice",
  columns: [1, 2, 3, 4, 5, 6, 7].map((n) => ({
    key: `c${n}`,
    label: `Column number ${n}`,
    labelTranslations: {},
    type: "text",
  })),
  rows: [1, 2].map((n) => ({
    record: `1140${n}`,
    url: `https://erp.example.com/${n}`,
    cells: [LONG, "x".repeat(80), LONG, "7", LONG, "8", LONG].map((value) => ({
      value,
      valueLabel: null,
      valueLabelTranslations: {},
      currency: null,
    })),
  })),
  more: true,
  capped: false,
  problem: null,
  silent: [],
  byOwnLogin: false,
};

test("a wide live answer scrolls in its own box on the phone", async ({ page: tab }) => {
  await signedInWithMockApi(tab, pageFixtures());
  await tab.route("**/world/things/*/queries/q1", (route) =>
    route.request().method() === "POST"
      ? route.fulfill({ headers: { "access-control-allow-origin": "*" }, json: WIDE_ANSWER })
      : route.fallback(),
  );
  await tab.goto(`/overview/${WORLD_THING.refId}`);
  await tab.getByRole("button", { name: LONG, exact: true }).first().click();
  const link = tab.getByRole("link", { name: "Open in warenwirtschaft 11401 (new tab)" });
  await expect(link).toBeVisible();
  expect(await overflowing(tab)).toEqual([]);
  // Words, not one letter below the other.
  expect((await link.boundingBox())!.height).toBeLessThan(50);
});

test("commissioning an agent from a thing fits the phone", async ({ page: tab }) => {
  const permissions = [...PERMISSIONS, "run:start"];
  await signedInWithMockApi(tab, {
    ...pageFixtures(),
    "/governance": {
      ...(pageFixtures()["/governance"] as Record<string, unknown>),
      permissions,
      callerPermissions: permissions,
    },
    "/agents/startable": [1, 2].map((n) => ({
      id: AGENT_ID.replace(/1$/, String(n)),
      name: LONG,
      roleTitle: LONG,
      status: "paused",
      departmentId: DEPARTMENT_ID,
      departmentName: LONG,
      byWatch: false,
    })),
  });
  await tab.goto(`/overview/${WORLD_THING.refId}`);
  await expect(tab.getByRole("link", { name: /^Ask Oscar about it/ })).toBeVisible();
  await tab.getByRole("button", { name: "Commission an agent" }).click();
  await tab.getByRole("combobox", { name: "Agent" }).selectOption({ index: 1 });
  await tab.getByRole("textbox", { name: "What is to be done?" }).fill(LONG);
  await expect(tab.getByRole("button", { name: "Start", exact: true })).toBeInViewport();
  expect(await overflowing(tab)).toEqual([]);
});

test("a plain text-sm field on another page is 16px, so iOS does not zoom", async ({
  page: tab,
}) => {
  await signedInWithMockApi(tab, pageFixtures());
  await tab.goto("/audit");
  const field = tab.getByPlaceholder("Category");
  await expect(field).toBeVisible();
  const size = await field.evaluate((el) => parseFloat(getComputedStyle(el).fontSize));
  expect(size).toBeGreaterThanOrEqual(16);
});

test("an approval holding a mail wraps its tool name and body", async ({ page: tab }) => {
  await signedInWithMockApi(tab, pageFixtures());
  await tab.goto(`/approvals?approval=${APPROVAL_ID}`);
  await expect(tab.getByText(APPROVAL.toolName).first()).toBeVisible();
  await tab.waitForLoadState("networkidle");
  expect(await overflowing(tab)).toEqual([]);
});

test("a run opened from a link takes the whole screen, with a way back", async ({ page: tab }) => {
  await signedInWithMockApi(tab, pageFixtures());
  await tab.goto(`/activity?run=${RUN_ID}`);
  const run = tab.getByRole("region", { name: "Run details" });
  await expect(run).toBeVisible();
  await tab.waitForLoadState("networkidle");
  // The run alone: the feed and its filters are not under it on a phone.
  await expect(tab.getByRole("combobox")).toHaveCount(0);
  await expect(tab.getByText(`— ${ACTIVITY.message}`)).toHaveCount(0);
  expect(await overflowing(tab)).toEqual([]);

  await tab.getByRole("button", { name: "Back to runs" }).click();
  await expect(tab).toHaveURL(/\/activity$/);
  await expect(run).toHaveCount(0);
  await expect(tab.getByRole("combobox")).toBeVisible();
  await expect(tab.getByText(`— ${ACTIVITY.message}`)).toBeVisible();
});

test("the install hint shows once, at the top, clear of the tab bar", async ({ page: tab }) => {
  // The device is an iPhone (playwright.config.ts): the hint names the steps.
  await signedInWithMockApi(tab, pageFixtures());
  await tab.goto("/agents");
  const hint = tab.getByRole("complementary", { name: "Install oc8" });
  await expect(hint).toBeVisible();
  await expect(hint).toContainText("Tap Share → Add to Home Screen");
  const hintBox = (await hint.boundingBox())!;
  const barBox = (await tab.getByRole("navigation", { name: "Tabs" }).boundingBox())!;
  expect(hintBox.y + hintBox.height).toBeLessThanOrEqual(barBox.y);

  // Not over the Copilot's chat.
  await tab.goto("/oscar");
  await expect(tab.getByRole("textbox", { name: "Message" })).toBeVisible();
  await expect(hint).toHaveCount(0);

  await tab.goto("/agents");
  await hint.getByRole("button", { name: "Dismiss" }).click();
  await expect(hint).toHaveCount(0);
  await tab.reload();
  await expect(tab.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await expect(hint).toHaveCount(0);
});

test("on a desktop-sized window the install hint is one slim row with an install button", async ({
  page: tab,
}) => {
  await tab.setViewportSize({ width: 1280, height: 800 });
  await signedInWithMockApi(tab, pageFixtures());
  await tab.goto("/agents");
  await expect(tab.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  const hint = tab.getByRole("complementary", { name: "Install oc8" });
  // Chromium offers its install prompt: the hint takes it over. Offered
  // until the page has hydrated and caught it (the server-rendered page is
  // visible a moment before the app listens).
  await expect(async () => {
    await tab.evaluate(() => {
      window.dispatchEvent(
        Object.assign(new Event("beforeinstallprompt", { cancelable: true }), {
          prompt: () => Promise.resolve(),
          userChoice: Promise.resolve({ outcome: "dismissed" }),
        }),
      );
    });
    await expect(hint).toBeVisible({ timeout: 500 });
  }).toPass({ timeout: 15_000 });
  await expect(hint).toContainText("Install oc8 as an app");
  await expect(hint.getByRole("button", { name: "Install" })).toBeVisible();
  expect((await hint.boundingBox())!.height).toBeLessThan(64);
  expect(await overflowing(tab)).toEqual([]);
  await hint.getByRole("button", { name: "Dismiss" }).click();
  await expect(hint).toHaveCount(0);
});

/** What sticks out past the screen's right edge, outermost first, or `[]`
 *  when nothing scrolls sideways (`scrollsSideways`). Names the elements so a
 *  failure says where to look. */
async function overflowing(tab: import("@playwright/test").Page): Promise<string[]> {
  if (!(await scrollsSideways(tab))) return [];
  return tab.evaluate(() => {
    const width = document.documentElement.clientWidth;
    const out: string[] = [];
    for (const el of document.querySelectorAll("main *, header *")) {
      const box = el.getBoundingClientRect();
      const parent = el.parentElement?.getBoundingClientRect();
      // Inside a container that scrolls (or clips) sideways is fine.
      let scrolls = false;
      for (let up = el.parentElement; up && !scrolls; up = up.parentElement) {
        scrolls = getComputedStyle(up).overflowX !== "visible";
      }
      if (
        !scrolls &&
        box.width > 0 &&
        box.right > width + 1 &&
        (!parent || parent.right <= width + 1)
      ) {
        const cls = typeof el.className === "string" ? el.className.slice(0, 120) : "";
        out.push(`${el.tagName.toLowerCase()}.${cls} (right ${Math.round(box.right)})`);
      }
    }
    return out.length > 0 ? out.slice(0, 10) : ["(the page scrolls sideways)"];
  });
}

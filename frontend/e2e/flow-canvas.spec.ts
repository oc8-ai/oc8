// The flow editor in a real browser: a stage dragged from the palette onto the
// canvas, two outcomes joined by dragging between handles, the fields set,
// the flow published (the request is checked) and the editor reopened on the
// published flow. At each width from 768 the editor fills the height, nothing
// scrolls sideways, and the inspector is a panel, drawer or sheet whose keys
// stay its own. A phone sees the same flow view-only. Served and signed in
// by e2e/mobile-harness.ts with a mocked API, like the mobile specs.
import { API_URL, defaultFixtures, expect, signedInWithMockApi, test } from "./mobile-harness";

const AGENT = { id: "00000000-0000-4000-8000-0000000000d1", name: "Buchhaltung" };
const DEPARTMENT = {
  id: "00000000-0000-4000-8000-0000000000e1",
  name: "Finance",
  icon: "Wallet",
  goal: "",
  okr: "",
  kpiLabel: "",
  kpiValue: "",
  activity: 0,
  accent: "200",
  promptCachingEnabled: false,
};
const FLOW_ID = "e2e-flow";

type Published = {
  spec: Record<string, unknown>;
  layout: Record<string, { x: number; y: number }>;
};

/** Signs in with every right the editor asks for and answers the lists it
 *  reads; `published` fills in once the flow is posted. */
async function openWithMockApi(
  page: import("@playwright/test").Page,
  {
    published = null,
    extra = {},
    mayManage = true,
    rights: granted,
  }: {
    published?: Published | null;
    extra?: Parameters<typeof signedInWithMockApi>[1];
    /** The server's answer for the flow: may the reader manage it. */
    mayManage?: boolean;
    rights?: string[];
  } = {},
) {
  const state: { published: Published | null } = { published };
  const rights = granted ?? [
    "flow:manage",
    "flow:view",
    "agent:view",
    "department:view",
    "trigger:manage",
    "trigger:view",
  ];
  await signedInWithMockApi(page, {
    ...extra,
    "/governance": {
      ...(defaultFixtures()["/governance"] as object),
      permissions: rights,
      callerPermissions: rights,
    },
    "/departments": { items: [DEPARTMENT], totalCount: 1 },
    "/agents": { items: [], totalCount: 0 },
    "/flows/startable-agents": [AGENT],
    "/flows": () =>
      state.published
        ? [
            {
              id: FLOW_ID,
              name: FLOW_ID,
              semver: "1.0.0",
              versionId: "v-1",
              spec: state.published.spec,
              runCount: 0,
              versionCount: 1,
              layout: state.published.layout,
              mayManage,
            },
          ]
        : [],
  });
  return state;
}

test("builds a flow by dragging, connecting and publishing it", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const state = await openWithMockApi(page);
  const posts: unknown[] = [];
  await page.route(`${API_URL}/flows`, async (route) => {
    const request = route.request();
    if (request.method() !== "POST") return route.fallback();
    const body = request.postDataJSON() as Published;
    posts.push(body);
    state.published = body;
    return route.fulfill({
      status: 200,
      headers: { "access-control-allow-origin": "*" },
      json: { id: "v-1", flowId: FLOW_ID, name: FLOW_ID, semver: "1.0.0" },
    });
  });

  await page.goto("/flows/new");
  const canvas = page.getByTestId("flow-editor-canvas");
  await expect(canvas.locator(".react-flow")).toBeVisible();

  // Two stages dragged from the palette, with the real mouse.
  const dragTo = async (name: string, position: { x: number; y: number }) =>
    page.getByRole("button", { name }).dragTo(canvas, { targetPosition: position });
  await dragTo("Add stage: Agent", { x: 220, y: 90 });
  const agent = page.getByTestId("graph-stage-stage-1");
  await expect(agent).toBeVisible();
  // The new stage is open in the inspector: pick its agent.
  const inspector = page.getByTestId("flow-inspector");
  await inspector
    .getByRole("radiogroup", { name: "Agent" })
    .getByRole("radio", { name: AGENT.name })
    .click();
  await inspector.getByLabel("Instruction").fill("Check the invoice");
  await inspector.getByLabel("Result field 1 name").fill("verdict");

  const settled = (await agent.boundingBox())!;
  const area = (await canvas.boundingBox())!;
  await dragTo("Add stage: Approval", {
    x: settled.x + settled.width / 2 - area.x + 60,
    y: settled.y + settled.height - area.y + 110,
  });
  const approval = page.getByTestId("graph-stage-stage-2");
  await expect(approval).toBeVisible();
  await inspector
    .getByRole("radiogroup", { name: "Department" })
    .getByRole("radio", { name: DEPARTMENT.name })
    .click();
  await inspector.getByLabel("Title", { exact: true }).fill("Release the invoice?");

  // Connect the agent's `completed` outcome to the approval by dragging
  // between the handles.
  const from = page.locator('.react-flow__handle[data-nodeid][data-handleid="completed"]').first();
  const to = approval.locator(".react-flow__handle.target");
  const a = (await from.boundingBox())!;
  const b = (await to.boundingBox())!;
  // The grab starts 8 px beside the dot, inside its invisible hit area.
  await page.mouse.move(a.x + a.width / 2 + 8, a.y + a.height / 2);
  await page.mouse.down();
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2 + 4, { steps: 12 });
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2, { steps: 4 });
  await page.mouse.up();
  await expect(page.getByTestId("graph-edge-label")).toHaveText("completed");

  // The flow's own fields: nothing is selected once the pane is clicked.
  await canvas.locator(".react-flow__pane").click({ position: { x: 40, y: 140 } });
  const panel = page.getByTestId("flow-panel");
  await panel.getByLabel("Flow id").fill(FLOW_ID);
  await panel.getByLabel("From department").selectOption({ label: DEPARTMENT.name });
  // Nothing starts a flow that was never published.
  await expect(panel.getByRole("heading", { name: "Starts" })).toBeVisible();
  await expect(panel).toContainText("Publish the flow first");
  await expect(panel.getByRole("button", { name: "Add trigger" })).toBeDisabled();

  await expect(page.getByRole("button", { name: "Nothing to fix" })).toBeVisible();

  await page.getByRole("button", { name: /^Publish 1\.0\.0$/ }).click();
  await expect(page).toHaveURL(new RegExp(`/flows/${FLOW_ID}/edit$`));

  expect(posts).toHaveLength(1);
  const { spec, layout } = posts[0] as Published;
  // A new flow names no flow to go onto; only the edit route does.
  expect(posts[0]).not.toHaveProperty("flowId");
  expect(spec).toMatchObject({
    id: FLOW_ID,
    version: "1.0.0",
    trigger: { from_department_id: DEPARTMENT.id, event: "work.requested" },
  });
  const stages = spec.stages as Record<string, unknown>[];
  expect(stages).toHaveLength(2);
  expect(stages[0]).toMatchObject({ id: "stage-1", kind: "agent" });
  expect(stages[1]).toMatchObject({
    id: "stage-2",
    kind: "approval",
    after: "stage-1.completed",
  });
  expect(Object.keys(layout).sort()).toEqual(["stage-1", "stage-2"]);
  // The published flow opens again, its stages where they were put.
  await expect(page.getByTestId("graph-stage-stage-2")).toBeVisible();
});

test("the canvas counts a published flow's triggers and opens its Starts section", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await openWithMockApi(page, {
    published: {
      spec: {
        id: FLOW_ID,
        version: "1.0.0",
        trigger: { from_department_id: DEPARTMENT.id, event: "work.requested" },
        stages: [{ id: "check", kind: "agent", agent: { agent_id: AGENT.id, instruction: "Go" } }],
      },
      layout: { check: { x: 80, y: 80 } },
    },
    extra: {
      [`/flows/${FLOW_ID}/triggers`]: [
        {
          id: "t-1",
          flowId: FLOW_ID,
          kind: "cron",
          name: "Weekday mornings",
          enabled: true,
          status: "active",
          cronExpression: "0 7 * * 1-5",
          timezone: "Europe/Berlin",
          nextRunAt: null,
          lastRunAt: null,
          lastSkipReason: null,
          eventSource: null,
          eventType: null,
          listeningAgentId: null,
          listeningAgentName: null,
          eventConfig: {},
          startData: { map: {}, fixed: {} },
          source: null,
          webhookUrl: null,
          createdByMemberId: null,
          createdByName: "E2E",
          actsForCreator: false,
          pollStatus: null,
        },
      ],
    },
  });
  await page.goto(`/flows/${FLOW_ID}/edit`);
  const badge = page.getByTestId("flow-trigger-badge");
  await expect(badge).toBeVisible();
  await expect(badge).toHaveText("1");
  await badge.click();
  const panel = page.getByTestId("flow-panel");
  await expect(panel.getByRole("heading", { name: "Starts" })).toBeVisible();
  const row = panel.getByTestId("flow-trigger");
  await expect(row).toContainText("Weekday mornings");
  await expect(row.getByRole("switch", { name: "Weekday mornings: on" })).toBeChecked();
  await panel.getByRole("button", { name: "Add trigger" }).click();
  await expect(panel.getByRole("radiogroup", { name: "Trigger kind" })).toBeVisible();
  await expect(panel.getByRole("radio", { name: "Webhook" })).toBeVisible();
});

test("the editor stays closed on a flow its reader may not manage", async ({ page }) => {
  // A seat in the flow's department without the flow toggle: the flow is
  // listed (every seat sees its department's flows), its editor is not.
  await page.setViewportSize({ width: 1440, height: 900 });
  await openWithMockApi(page, {
    published: {
      spec: {
        id: FLOW_ID,
        version: "1.0.0",
        trigger: { from_department_id: DEPARTMENT.id, event: "work.requested" },
        stages: [{ id: "check", kind: "agent", agent: { agent_id: AGENT.id, instruction: "Go" } }],
      },
      layout: { check: { x: 80, y: 80 } },
    },
    mayManage: false,
    rights: ["agent:view", "department:view"],
  });
  await page.goto(`/flows/${FLOW_ID}/edit`);
  await expect(page.getByText("No access")).toBeVisible();
  await expect(page.getByTestId("flow-panel")).toHaveCount(0);
  await expect(page.getByTestId("flow-trigger-badge")).toHaveCount(0);
});

test("a Copilot draft opens in a new flow with its stages placed", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await openWithMockApi(page);
  await page.route(`${API_URL}/copilot/flow-drafts/x`, (route) =>
    route.fulfill({
      status: 200,
      headers: { "access-control-allow-origin": "*" },
      json: {
        id: "x",
        spec: {
          id: "quote",
          version: "1.0.0",
          trigger: { from_department_id: DEPARTMENT.id, event: "work.requested" },
          stages: [
            { id: "draft", kind: "agent", title: "Draft", agent: { agent_id: AGENT.id } },
            {
              id: "release",
              kind: "approval",
              title: "Release",
              after: "draft.completed",
              approval: { department_id: DEPARTMENT.id, title: "Release the quote?" },
            },
          ],
        },
        // Only the first stage has a place: the other is auto-arranged.
        layout: { draft: { x: 40, y: 40 } },
        flowId: null,
        baseSemver: null,
        expiresAt: null,
      },
    }),
  );
  await page.goto("/flows/new?draft=x");
  const draft = page.getByTestId("graph-stage-draft");
  const release = page.getByTestId("graph-stage-release");
  await expect(draft).toBeVisible();
  await expect(release).toBeVisible();
  const a = (await draft.boundingBox())!;
  const b = (await release.boundingBox())!;
  // Laid out apart, not stacked on one spot.
  expect(Math.abs(a.x - b.x) + Math.abs(a.y - b.y)).toBeGreaterThan(40);
  await expect(page.getByRole("button", { name: "Undo" })).toBeEnabled();
  // The param is dropped: a reload opens the kept draft.
  await expect(page).toHaveURL(/\/flows\/new$/);
});

test("a stage opens with Enter, Escape closes it and Delete removes it", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await openWithMockApi(page);
  await page.goto("/flows/new");
  await page.getByRole("button", { name: "Add stage: Approval" }).click();
  const inspector = page.getByTestId("flow-inspector");
  await expect(inspector.getByLabel("Stage id")).toHaveValue("stage-1");

  await page.keyboard.press("Escape");
  await expect(page.getByTestId("flow-panel")).toBeVisible();

  const node = page.locator(".react-flow__node").first();
  await node.focus();
  await page.keyboard.press("Enter");
  await expect(inspector.getByLabel("Stage id")).toHaveValue("stage-1");
  await node.focus();
  await page.keyboard.press("Delete");
  await expect(page.locator(".react-flow__node")).toHaveCount(0);
});

test("a phone sees the flow view-only, with a hint", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openWithMockApi(page);
  await page.goto("/flows/new");
  await expect(page.getByText(/Edit on a larger screen/)).toBeVisible();
  await expect(page.getByRole("button", { name: /^Add stage/ })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Undo" })).toHaveCount(0);
});

/** Whether the page itself can be scrolled sideways. */
const overflows = (page: import("@playwright/test").Page) =>
  page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);

for (const [width, form] of [
  [768, "sheet"],
  [1024, "drawer"],
  [1280, "panel"],
  [1440, "panel"],
] as const) {
  test(`at ${width} px the canvas fills the height and the inspector is a ${form}`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await openWithMockApi(page);
    await page.goto("/flows/new");
    const canvas = page.getByTestId("flow-editor-canvas");
    await expect(canvas.locator(".react-flow")).toBeVisible();
    expect(await overflows(page)).toBe(false);
    const box = (await canvas.boundingBox())!;
    expect(box.height).toBeGreaterThanOrEqual(900 * 0.6);

    await page.getByRole("button", { name: "Add stage", exact: true }).click();
    await page.getByRole("menuitem", { name: "Approval" }).click();
    const container = page.getByTestId("flow-inspector-container");
    await expect(container).toHaveAttribute("data-form", form);
    await expect(container.getByLabel("Stage id")).toHaveValue("stage-1");
    expect(await overflows(page)).toBe(false);
    // The rail only where the inspector is a panel.
    await expect(page.getByRole("region", { name: "Stages to add" })).toHaveCount(
      form === "panel" ? 1 : 0,
    );
  });
}

for (const width of [1100, 900]) {
  test(`at ${width} px keys in the inspector stay there; Escape closes it, then deselects`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await openWithMockApi(page);
    await page.goto("/flows/new");
    await page.getByRole("button", { name: "Add stage", exact: true }).click();
    await page.getByRole("menuitem", { name: "Approval" }).click();
    const container = page.getByTestId("flow-inspector-container");
    const nodes = page.locator(".react-flow__node");
    await expect(container).toBeVisible();

    // Delete on a control of the inspector is not the stage's.
    await container.getByRole("button", { name: "Close the inspector" }).focus();
    await page.keyboard.press("Delete");
    await page.keyboard.press("Backspace");
    await expect(nodes).toHaveCount(1);

    // Escape closes the inspector first; the stage stays selected ...
    await page.keyboard.press("Escape");
    await expect(container).toHaveCount(0);
    // ... and the next Escape lets go of it, so Delete removes nothing.
    await page.keyboard.press("Escape");
    await page.keyboard.press("Delete");
    await expect(nodes).toHaveCount(1);

    // Picked again and closed, the stage is still selected: Delete removes it.
    await nodes.first().click();
    await expect(container).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(container).toHaveCount(0);
    await page.keyboard.press("Delete");
    await expect(nodes).toHaveCount(0);
  });
}

test("at 1200 px the open drawer leaves the toolbar's Publish button in reach", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1200, height: 900 });
  await openWithMockApi(page);
  await page.goto("/flows/new");
  await page.getByRole("button", { name: "Add stage", exact: true }).click();
  await page.getByRole("menuitem", { name: "Approval" }).click();
  const container = page.getByTestId("flow-inspector-container");
  await expect(container).toHaveAttribute("data-form", "drawer");
  const publish = page.getByRole("button", { name: /^Publish/ });
  await expect(publish).toBeVisible();
  // Nothing covers it: the topmost element at its centre is the button.
  const box = (await publish.boundingBox())!;
  const drawer = (await container.boundingBox())!;
  expect(drawer.y).toBeGreaterThanOrEqual(box.y + box.height);
  const hit = await publish.evaluate((el) => {
    const r = el.getBoundingClientRect();
    const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    return !!top && el.contains(top);
  });
  expect(hit).toBe(true);
});

test("at 1280 px the widest kept inspector beside the open sidebar leaves the canvas room", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.addInitScript(() => {
    window.localStorage.setItem("oc8.flowInspectorWidth", "40");
    window.localStorage.setItem("oc8-sidebar-collapsed", "0");
  });
  await openWithMockApi(page);
  await page.goto("/flows/new");
  const canvas = page.getByTestId("flow-editor-canvas");
  await expect(canvas.locator(".react-flow")).toBeVisible();
  await expect(page.getByRole("navigation").first()).toBeVisible();
  await expect(page.getByTestId("flow-inspector-container")).toHaveAttribute("data-width", "40");
  expect(await overflows(page)).toBe(false);
  expect((await canvas.boundingBox())!.width).toBeGreaterThanOrEqual(20 * 16);
});

test("on a short screen (1280 x 720) the canvas still takes most of the height", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await openWithMockApi(page);
  await page.goto("/flows/new");
  const canvas = page.getByTestId("flow-editor-canvas");
  await expect(canvas.locator(".react-flow")).toBeVisible();
  expect((await canvas.boundingBox())!.height).toBeGreaterThanOrEqual(720 * 0.6);
  expect(await overflows(page)).toBe(false);
});

test("beside the open drawer a press on another stage opens it; on the empty canvas closes", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1100, height: 900 });
  await openWithMockApi(page);
  await page.goto("/flows/new");
  const add = async (kind: string) => {
    await page.getByRole("button", { name: "Add stage", exact: true }).click();
    await page.getByRole("menuitem", { name: kind }).click();
  };
  const container = page.getByTestId("flow-inspector-container");
  await add("Agent");
  await expect(container.getByLabel("Stage id")).toHaveValue("stage-1");
  await page.keyboard.press("Escape");
  await add("Approval");
  await expect(container.getByLabel("Stage id")).toHaveValue("stage-2");
  // The view glides to the new stage: measure once it has settled.
  const settledBox = async (testId: string) => {
    let last = "";
    for (;;) {
      const box = (await page.getByTestId(testId).boundingBox())!;
      const now = JSON.stringify(box);
      if (now === last) return box;
      last = now;
      await page.waitForTimeout(150);
    }
  };
  await settledBox("graph-stage-stage-2");
  // The new stage came into view left of the drawer.
  const drawer = await settledBox("flow-inspector-container");
  const second = await settledBox("graph-stage-stage-2");
  expect(second.x + second.width).toBeLessThanOrEqual(drawer.x);

  const pane = (await page.locator(".react-flow__pane").boundingBox())!;
  expect(second.x).toBeGreaterThanOrEqual(pane.x);

  // Both stages in view (the drawer closed, the view fitted), stage-2 picked
  // by a click: the drawer opens without moving the view.
  await page.keyboard.press("Escape");
  await expect(container).toHaveCount(0);
  await page.locator(".react-flow__controls-fitview").click();
  // The stages stack in one column, centred: zoomed out far enough, the
  // column fits left of the drawer that opens next.
  for (let i = 0; i < 8; i++) await page.locator(".react-flow__controls-zoomout").click();
  await settledBox("graph-stage-stage-1");
  await page.getByTestId("graph-stage-stage-2").click();
  await expect(container.getByLabel("Stage id")).toHaveValue("stage-2");
  const first = await settledBox("graph-stage-stage-1");
  const open = await settledBox("flow-inspector-container");
  expect(first.x).toBeGreaterThanOrEqual(pane.x);
  expect(first.x + first.width).toBeLessThanOrEqual(open.x);
  // A press on stage-1 beside the drawer opens it there.
  await page.mouse.click(first.x + 30, first.y + 20);
  await expect(container.getByLabel("Stage id")).toHaveValue("stage-1");

  const canvas = (await page.getByTestId("flow-editor-canvas").boundingBox())!;
  await page.mouse.click(canvas.x + 40, canvas.y + canvas.height - 200);
  await expect(container).toHaveCount(0);
});

test("at 1100 px a long title and its id leave the inspector without a sideways scroll", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1100, height: 900 });
  await openWithMockApi(page);
  await page.goto("/flows/new");
  const container = page.getByTestId("flow-inspector-container");
  const add = async (kind: string) => {
    await page.getByRole("button", { name: "Add stage", exact: true }).click();
    await page.getByRole("menuitem", { name: kind }).click();
  };
  await add("Agent");
  // One long word: no dash for the outcome label to wrap at.
  const long = "Auftragsbestätigungsprüfungsverfahrensdokumentationsablage";
  await container.getByLabel("Stage title").fill(long);
  const id = "auftragsbestaetigungspruefungsverfahrensdokument";
  await expect(container.getByLabel("Stage id")).toHaveValue(id);
  await page.keyboard.press("Escape");
  await add("Approval");
  // The second stage may start after the first: its long outcome is listed.
  await expect(container.getByLabel(`${id}.completed`)).toBeVisible();
  await container.getByRole("button", { name: "Advanced" }).click();
  await expect(container.getByLabel("Stage id")).toBeVisible();
  const body = page.getByTestId("flow-inspector-body");
  const sizes = await body.evaluate((el) => ({ scroll: el.scrollWidth, client: el.clientWidth }));
  expect(sizes.scroll).toBeLessThanOrEqual(sizes.client);
  expect(await overflows(page)).toBe(false);
});

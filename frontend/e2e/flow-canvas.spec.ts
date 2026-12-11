// The flow editor in a real browser: a stage dragged from the palette onto the
// canvas, two outcomes joined by dragging between handles, the fields set,
// the flow published (the request is checked) and the editor reopened on the
// published flow. A phone sees the same flow view-only. Served and signed in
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
async function openWithMockApi(page: import("@playwright/test").Page) {
  const state: { published: Published | null } = { published: null };
  await signedInWithMockApi(page, {
    "/governance": {
      ...(defaultFixtures()["/governance"] as object),
      permissions: ["flow:manage", "flow:view", "agent:view", "department:view"],
      callerPermissions: ["flow:manage", "flow:view", "agent:view", "department:view"],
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
  await inspector.getByLabel("Agent", { exact: true }).selectOption({ label: AGENT.name });
  await inspector.getByLabel("Instruction").fill("Check the invoice");
  await inspector.getByLabel("Result field 1 name").fill("verdict");

  // The view fits the first stage when it appears: zoom out for room, and
  // let it settle before dropping the second stage below the first.
  await page.getByRole("button", { name: "Zoom out" }).click({ clickCount: 2 });
  let settled = (await agent.boundingBox())!;
  await expect
    .poll(async () => {
      const now = (await agent.boundingBox())!;
      const same = now.x === settled.x && now.y === settled.y && now.width === settled.width;
      settled = now;
      return same;
    })
    .toBe(true);
  const area = (await canvas.boundingBox())!;
  await dragTo("Add stage: Approval", {
    x: settled.x + settled.width / 2 - area.x + 60,
    y: settled.y + settled.height - area.y + 110,
  });
  const approval = page.getByTestId("graph-stage-stage-2");
  await expect(approval).toBeVisible();
  await inspector
    .getByLabel("Department", { exact: true })
    .selectOption({ label: DEPARTMENT.name });
  await inspector.getByLabel("Title", { exact: true }).fill("Release the invoice?");

  // Connect the agent's `completed` outcome to the approval by dragging
  // between the handles.
  const from = page.locator('.react-flow__handle[data-nodeid][data-handleid="completed"]').first();
  const to = approval.locator(".react-flow__handle.target");
  const a = (await from.boundingBox())!;
  const b = (await to.boundingBox())!;
  await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2);
  await page.mouse.down();
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2 + 4, { steps: 12 });
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2, { steps: 4 });
  await page.mouse.up();
  await expect(page.getByTestId("graph-edge-label")).toHaveText("completed");

  // The flow's own fields: nothing is selected once the pane is clicked.
  await canvas.locator(".react-flow__pane").click({ position: { x: 40, y: 40 } });
  const panel = page.getByTestId("flow-panel");
  await panel.getByLabel("Flow id").fill(FLOW_ID);
  await panel.getByLabel("From department").selectOption({ label: DEPARTMENT.name });
  await panel.getByLabel("Trigger event").fill("work.requested");

  const problems = page.getByTestId("flow-problems");
  await expect(problems).toContainText("Nothing to fix");

  await page.getByRole("button", { name: /^Publish 1\.0\.0$/ }).click();
  await expect(page).toHaveURL(new RegExp(`/flows/${FLOW_ID}/edit$`));

  expect(posts).toHaveLength(1);
  const { spec, layout } = posts[0] as Published;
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

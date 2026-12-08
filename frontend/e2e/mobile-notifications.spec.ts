// The notifications sheet on a phone (390 x 844): one list, behind the one
// header bell, and nothing in its header under the close button.
import { expect, signedInWithMockApi, test } from "./mobile-harness";

const NOTIFICATIONS = [1, 2, 3].map((n) => ({
  id: `00000000-0000-4000-8000-00000000010${n}`,
  kind: "board.available",
  subjectId: null,
  title: { en: `Board ${n} is ready`, de: `Board ${n} ist bereit` },
  body: { en: `Details ${n}`, de: `Details ${n}` },
  link: "/agents",
  createdAt: new Date(Date.now() - n * 60_000).toISOString(),
  read: n === 3,
}));

test.beforeEach(async ({ page }) => {
  await signedInWithMockApi(page, {
    "/notifications/unread-count": { count: 2 },
    "/notifications": { items: NOTIFICATIONS, totalCount: 3, nextCursor: null },
  });
});

test("the close control overlaps no other control in the sheet's header", async ({ page }) => {
  await page.goto("/agents");
  const bell = page.getByRole("banner").getByRole("button", { name: "Notifications" });
  // The badge shows once the page is hydrated and the count has arrived.
  await expect(bell).toContainText("2");
  await bell.click();
  const sheet = page.getByRole("dialog");
  await expect(sheet.getByText("Board 1 is ready")).toBeVisible();

  const close = sheet.getByRole("button", { name: "Close" });
  await expect(close).toHaveCount(1);
  // Measured once the sheet has slid in.
  const viewport = page.viewportSize()!;
  await expect
    .poll(async () => {
      const b = await close.boundingBox();
      return b ? b.x + b.width : Infinity;
    })
    .toBeLessThanOrEqual(viewport.width);
  const closeBox = (await close.boundingBox())!;

  const header = sheet.locator("> div").first();
  const controls = header.getByRole("button").or(header.getByRole("tab"));
  const count = await controls.count();
  expect(count).toBeGreaterThan(2);
  for (let i = 0; i < count; i++) {
    const control = controls.nth(i);
    if ((await control.getAttribute("aria-label")) === "Close") continue;
    const box = (await control.boundingBox())!;
    const apart =
      box.x + box.width <= closeBox.x ||
      closeBox.x + closeBox.width <= box.x ||
      box.y + box.height <= closeBox.y ||
      closeBox.y + closeBox.height <= box.y;
    expect(apart, `header control ${i} overlaps the close button`).toBe(true);
  }

  // The close button is on screen and works.
  expect(closeBox.x + closeBox.width).toBeLessThanOrEqual(viewport.width);
  await close.click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

test("one bell in the header, badged with the unread count", async ({ page }) => {
  await page.goto("/agents");
  const bells = page.getByRole("banner").getByRole("button", { name: /notifications|alerts/i });
  await expect(bells).toHaveCount(1);
  await expect(bells).toContainText("2");
});

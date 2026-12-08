// The Copilot as a phone chat (390 x 844): the composer stays on screen above
// the tab bar, the chat list opens from the chat header and closes on a pick,
// and nothing makes the page scroll sideways.
import type { Page } from "@playwright/test";

import {
  CHATS,
  defaultFixtures,
  expect,
  scrollsSideways,
  signedInWithMockApi,
  test,
} from "./mobile-harness";
import { GREETING_LINES, GREETING_TITLES } from "../src/lib/greetings";

test.beforeEach(async ({ page }) => {
  await signedInWithMockApi(page);
});

test("the composer ends on screen, above the tab bar", async ({ page }) => {
  await page.goto("/copilot");
  const message = page.getByRole("textbox", { name: "Message" });
  await expect(message).toBeVisible();
  const tabs = page.getByRole("navigation", { name: "Tabs" });
  await expect(tabs).toBeVisible();

  const send = page.getByRole("button", { name: "Send" });
  const sendBox = (await send.boundingBox())!;
  const tabsBox = (await tabs.boundingBox())!;
  const viewport = page.viewportSize()!;
  expect(sendBox.y + sendBox.height).toBeLessThanOrEqual(tabsBox.y);
  expect(tabsBox.y + tabsBox.height).toBeLessThanOrEqual(viewport.height + 0.5);
  // Close above the bar, not floating mid-screen: at most the composer's own
  // bottom padding (1rem) and a little of its frame between them.
  expect(tabsBox.y - (sendBox.y + sendBox.height)).toBeLessThan(40);
  // The page itself does not scroll: the chat scrolls inside its column.
  expect(
    await page.evaluate(() => document.documentElement.scrollHeight <= window.innerHeight),
  ).toBe(true);
});

test("the composer is one calm line until it is used, with three tabs below", async ({ page }) => {
  await page.goto("/copilot");
  const message = page.getByRole("textbox", { name: "Message" });
  await expect(message).toBeVisible();
  const plus = page.getByRole("button", { name: /Add files or context/ });
  await expect(plus).toHaveCount(0);
  // The whole composer card: one line, send beside it.
  const card = message.locator("xpath=..");
  await expect.poll(async () => (await card.boundingBox())!.height).toBeLessThanOrEqual(64);
  await expect(page.getByRole("button", { name: "Send" })).toBeVisible();

  const tabs = page.getByRole("navigation", { name: "Tabs" });
  await expect(tabs.getByRole("link")).toHaveCount(3);
  await expect(tabs.getByRole("button")).toHaveCount(0);

  // A tap on the line opens it: every control is one focus away.
  await message.click();
  await expect(plus).toBeVisible();
  await expect(page.getByRole("button", { name: /^Model:/ })).toBeVisible();
  // Using a control does not close it again.
  await plus.click();
  await page.keyboard.press("Escape");
  await expect(plus).toBeVisible();
  // Leaving with nothing written folds it back.
  await page.getByRole("banner").click({ position: { x: 200, y: 30 } });
  await expect(plus).toHaveCount(0);
});

test("the tab bar steps aside while the keyboard is open", async ({ page }) => {
  await page.goto("/copilot");
  const message = page.getByRole("textbox", { name: "Message" });
  const tabs = page.getByRole("navigation", { name: "Tabs" });
  await expect(tabs).toBeVisible();
  await message.click();
  // Android-style keyboard: the layout viewport shrinks (interactive-widget
  // resizes-content) while a field has focus.
  await page.setViewportSize({ width: 390, height: 480 });
  await expect(tabs).toHaveCount(0);
  const send = page.getByRole("button", { name: "Send" });
  const box = (await send.boundingBox())!;
  // The composer sits on the bottom edge, not above an empty bar's room.
  expect(480 - (box.y + box.height)).toBeLessThan(40);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(tabs).toBeVisible();
});

test("typing does not zoom: the composer is at least 16px", async ({ page }) => {
  await page.goto("/copilot");
  const message = page.getByRole("textbox", { name: "Message" });
  await expect(message).toBeVisible();
  // iOS Safari zooms into a focused field under 16px.
  const size = await message.evaluate((el) => parseFloat(getComputedStyle(el).fontSize));
  expect(size).toBeGreaterThanOrEqual(16);
});

test("with the keyboard open, the composer sits right above it", async ({ page }) => {
  await page.goto("/copilot");
  const send = page.getByRole("button", { name: "Send" });
  await expect(send).toBeVisible();
  // What hooks/use-keyboard-inset.ts publishes when iOS's keyboard covers
  // the bottom 300 px; the tab bar is then behind the keyboard.
  const keyboard = 300;
  await page.evaluate(
    (px) => document.documentElement.style.setProperty("--keyboard-inset", `${px}px`),
    keyboard,
  );
  const keyboardTop = page.viewportSize()!.height - keyboard;
  await expect
    .poll(async () => {
      const box = (await send.boundingBox())!;
      return keyboardTop - (box.y + box.height);
    })
    // Above the keyboard by the composer's padding and frame, not also by
    // the height of the tab bar hidden behind it.
    .toBeGreaterThanOrEqual(0);
  const box = (await send.boundingBox())!;
  expect(keyboardTop - (box.y + box.height)).toBeLessThan(40);
});

test("the chat list opens from the chat header and closes on a pick", async ({ page }) => {
  await page.goto("/copilot");
  const header = page.getByTestId("copilot-chat-header");
  await expect(header).toBeVisible();
  // Not a side column on a phone.
  await expect(page.getByRole("navigation", { name: "Chats" })).toHaveCount(0);

  await header.getByRole("button", { name: "Chats" }).click();
  const sheet = page.getByRole("dialog", { name: "Chats" });
  await expect(sheet).toBeVisible();
  await sheet.getByRole("button", { name: CHATS[1].title, exact: true }).click();
  await expect(sheet).toBeHidden();
  await expect(page).toHaveURL(new RegExp(`session=${CHATS[1].id}`));

  // A new chat closes it too.
  await header.getByRole("button", { name: "Chats" }).click();
  await expect(sheet).toBeVisible();
  await sheet.getByRole("button", { name: "New chat" }).click();
  await expect(sheet).toBeHidden();
});

// One calm line: the menu, the title (or the Copilot) and a button or two.
async function expectOneLineHeader(page: Page) {
  const header = page.getByRole("banner");
  // The phone header takes over once the page knows it is on a phone.
  await expect(header.getByRole("button", { name: "Open menu" })).toBeVisible();
  const box = (await header.boundingBox())!;
  // 64 px, plus the notch when installed (none in the test browser).
  const safeTop = await page.evaluate(() => {
    const probe = document.createElement("div");
    probe.style.paddingTop = "env(safe-area-inset-top, 0px)";
    document.body.appendChild(probe);
    const px = parseFloat(getComputedStyle(probe).paddingTop) || 0;
    probe.remove();
    return px;
  });
  expect(box.height).toBeLessThanOrEqual(64 + safeTop);
  // No child sits on a second line: every shown one is centred on the same line.
  const centres = await header.evaluate((el) =>
    [...el.children]
      .map((c) => c.getBoundingClientRect())
      .filter((r) => r.width > 0 && r.height > 0)
      .map((r) => r.top + r.height / 2),
  );
  expect(centres.length).toBeGreaterThanOrEqual(2);
  for (const centre of centres) expect(Math.abs(centre - centres[0])).toBeLessThanOrEqual(2);
  expect(await scrollsSideways(page)).toBe(false);
}

test("the header stays on one line, on the Copilot and elsewhere", async ({ page }) => {
  await page.goto("/copilot");
  await expect(page.getByRole("textbox", { name: "Message" })).toBeVisible();
  await expect(page.getByRole("banner").getByRole("button", { name: "New chat" })).toBeVisible();
  await expect(page.getByRole("banner").getByRole("button", { name: "Chats" })).toBeVisible();
  await expectOneLineHeader(page);

  await page.goto("/agents");
  await expect(page.getByRole("banner").getByRole("heading", { level: 1 })).toBeVisible();
  await expectOneLineHeader(page);
});

test("the drawer holds the settings the header gave up", async ({ page }) => {
  await page.goto("/agents");
  await page.getByRole("banner").getByRole("button", { name: "Open menu" }).click();
  const footer = page.getByTestId("drawer-footer");
  await expect(footer).toBeVisible();
  await expect(footer.getByRole("button", { name: "Sign out" })).toBeVisible();
  await expect(footer.getByRole("button", { name: "Change language" })).toBeVisible();
  await expect(footer.getByRole("button", { name: /light mode|dark mode/ })).toBeVisible();
  await expect(footer.getByRole("link", { name: "Profile" })).toBeVisible();
});

test("nothing scrolls sideways", async ({ page }) => {
  await page.goto("/copilot");
  await expect(page.getByRole("textbox", { name: "Message" })).toBeVisible();
  expect(await scrollsSideways(page)).toBe(false);
  // A chat with a long link, a long code line and a wide table.
  await page.goto(`/copilot?session=${CHATS[0].id}`);
  await expect(page.getByText("INV/2026/00042")).toBeVisible();
  expect(await scrollsSideways(page)).toBe(false);
});

// An answer that is being written: the chat's session lists an active run, and
// the run takes messages, so the composer offers Steer now / Send after. (The
// answer itself streams over a WebSocket the harness does not serve; the busy
// composer needs only the run being active.)
const RUN_ID = "00000000-0000-4000-8000-0000000000d1";
async function openBusyChat(page: Page) {
  const session = defaultFixtures()["/chat/sessions/*"] as (u: URL) => object;
  await signedInWithMockApi(page, {
    "/chat/sessions/*": (url: URL) => ({
      ...session(url),
      activeRuns: [{ runId: RUN_ID, replyToId: null, state: "running" }],
    }),
    "/chat/audio/capabilities": { speechToText: true },
    "/runs/*/steering": { mayWrite: true, acceptsInputs: true, inputs: [] },
  });
  await page.goto(`/copilot?session=${CHATS[1].id}`);
}

test("the dictation and send controls keep their place while the Copilot answers", async ({
  page,
}) => {
  await signedInWithMockApi(page, { "/chat/audio/capabilities": { speechToText: true } });
  await page.goto(`/copilot?session=${CHATS[1].id}`);
  const dictate = page.getByRole("button", { name: "Dictate a message" });
  const slot = page.getByTestId("composer-send-slot");
  await expect(dictate).toBeVisible();
  const idle = { dictate: (await dictate.boundingBox())!, slot: (await slot.boundingBox())! };
  expect(idle.slot.width).toBeGreaterThanOrEqual(43.5);

  // The same chat with an answer running.
  await openBusyChat(page);
  await expect(page.getByRole("button", { name: "Stop the answer" })).toBeVisible();
  const row = slot.locator("..");
  const sameSpot = async () => {
    const d = (await dictate.boundingBox())!;
    const sl = (await slot.boundingBox())!;
    expect(Math.abs(d.x - idle.dictate.x)).toBeLessThanOrEqual(1);
    expect(Math.abs(sl.x - idle.slot.x)).toBeLessThanOrEqual(1);
    expect(Math.abs(sl.width - idle.slot.width)).toBeLessThanOrEqual(1);
    expect(await row.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
  };
  await sameSpot(); // Stop

  // Text typed: the one icon with the menu, in the same place.
  await page.getByRole("textbox", { name: "Message" }).fill("and then April");
  const menu = page.getByRole("button", { name: "Send while it answers" });
  await expect(menu).toBeVisible();
  await sameSpot();
  await menu.click();
  await expect(page.getByRole("menuitem", { name: /Steer now/ })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: /Send after/ })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "Stop the answer" })).toBeVisible();
  await sameSpot();
  expect(await scrollsSideways(page)).toBe(false);
});

test("an empty chat greets with a serif title under the octopus", async ({ page }) => {
  // A Wednesday morning, local time: the title comes from the morning pool.
  await page.clock.setFixedTime(new Date(2026, 11, 9, 8, 0, 0));
  await page.goto("/copilot");
  const title = page.locator("h2.font-serif").first();
  await expect(title).toBeVisible();
  const text = ((await title.textContent()) ?? "").trim();
  expect(text.length).toBeGreaterThan(1);
  // Not a placeholder: one of the pool's English titles, with or without a name.
  const titles = GREETING_TITLES.map(([en]) => en.replace(", {name}", "").replace("{name}", ""));
  expect(titles.some((t) => t.length > 0 && text.startsWith(t.replace(/\?$/, "")))).toBe(true);
  const line = title.locator("xpath=following-sibling::p");
  expect(GREETING_LINES.map(([en]) => en)).toContain(((await line.textContent()) ?? "").trim());
  // The octopus sits above the title, and the title is serif.
  const octopus = (await title.locator("xpath=../preceding-sibling::*[1]").boundingBox())!;
  const box = (await title.boundingBox())!;
  expect(box.y).toBeGreaterThan(octopus.y);
  expect(await title.evaluate((el) => getComputedStyle(el).fontFamily)).toMatch(
    /serif|Georgia|Times/i,
  );
  expect(await scrollsSideways(page)).toBe(false);
});

// The Copilot as a phone chat (390 x 844): the composer stays on screen above
// the tab bar, the chat list opens from the chat header and closes on a pick,
// and nothing makes the page scroll sideways.
import { CHATS, expect, scrollsSideways, signedInWithMockApi, test } from "./mobile-harness";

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

test("nothing scrolls sideways", async ({ page }) => {
  await page.goto("/copilot");
  await expect(page.getByRole("textbox", { name: "Message" })).toBeVisible();
  expect(await scrollsSideways(page)).toBe(false);
  // A chat with a long link, a long code line and a wide table.
  await page.goto(`/copilot?session=${CHATS[0].id}`);
  await expect(page.getByText("INV/2026/00042")).toBeVisible();
  expect(await scrollsSideways(page)).toBe(false);
});

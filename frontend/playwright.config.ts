// Browser checks that jsdom cannot make (`npm run test:e2e`). They serve their
// own pages; no app or backend needs to run. The `mobile-*` specs run the real
// app on a phone-sized Chromium, served and signed in by e2e/mobile-harness.ts
// with a mocked API; `canvas` does the same for the flow editor on a desktop.
import { tmpdir } from "node:os";
import { join } from "node:path";

import { defineConfig, devices } from "@playwright/test";

const MOBILE_SPECS = /mobile-.*\.spec\.ts$/;
const APP_SPECS = /(mobile-|flow-canvas).*\.spec\.ts$/;

export default defineConfig({
  testDir: "e2e",
  outputDir: join(tmpdir(), "oc8-playwright"),
  reporter: "list",
  use: { headless: true },
  projects: [
    { name: "chromium", use: { browserName: "chromium" }, testIgnore: APP_SPECS },
    { name: "firefox", use: { browserName: "firefox" }, testIgnore: APP_SPECS },
    {
      // iPhone 13's screen (390 x 844, touch) in Chromium; one worker, so one
      // dev server.
      name: "mobile",
      testMatch: MOBILE_SPECS,
      workers: 1,
      timeout: 60_000,
      use: {
        ...devices["iPhone 13"],
        browserName: "chromium",
        defaultBrowserType: "chromium",
      },
    },
    {
      // The flow editor on a desktop screen, in the real app (same harness).
      name: "canvas",
      testMatch: /flow-canvas\.spec\.ts$/,
      workers: 1,
      timeout: 60_000,
      use: { browserName: "chromium", viewport: { width: 1440, height: 900 } },
    },
  ],
});

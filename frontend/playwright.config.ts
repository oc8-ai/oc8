// Browser checks that jsdom cannot make (`npm run test:e2e`). They serve their
// own pages; no app or backend needs to run. The `mobile-*` specs run the real
// app on a phone-sized Chromium, served and signed in by e2e/mobile-harness.ts
// with a mocked API.
import { tmpdir } from "node:os";
import { join } from "node:path";

import { defineConfig, devices } from "@playwright/test";

const MOBILE_SPECS = /mobile-.*\.spec\.ts$/;

export default defineConfig({
  testDir: "e2e",
  outputDir: join(tmpdir(), "oc8-playwright"),
  reporter: "list",
  use: { headless: true },
  projects: [
    { name: "chromium", use: { browserName: "chromium" }, testIgnore: MOBILE_SPECS },
    { name: "firefox", use: { browserName: "firefox" }, testIgnore: MOBILE_SPECS },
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
  ],
});

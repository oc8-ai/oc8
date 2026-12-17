// The Copilot is called Oscar, and so is its page: /oscar. Old /copilot links
// (bookmarks, notifications, installed apps) land on the same thing there.
import { readFileSync } from "node:fs";
import { join } from "node:path";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  isRedirect,
} from "@tanstack/react-router";
import { describe, expect, it } from "vitest";
import { Route as CopilotRedirect } from "@/routes/copilot";

const SESSION = "6f1c2b9e-3d4a-4c5b-9e8f-0a1b2c3d4e5f";

type BeforeLoad = (ctx: { location: { search: Record<string, unknown> } }) => unknown;
const beforeLoad = (CopilotRedirect as unknown as { options: { beforeLoad: BeforeLoad } }).options
  .beforeLoad;

function thrownBy(search: Record<string, unknown>): unknown {
  try {
    beforeLoad({ location: { search } });
  } catch (e) {
    return e;
  }
  return undefined;
}

describe("/copilot redirects to /oscar", () => {
  it("/copilot?session=abc goes to /oscar?session=abc", () => {
    const thrown = thrownBy({ session: "abc" });
    expect(isRedirect(thrown)).toBe(true);
    const { options } = thrown as { options: { to: string; search: unknown } };
    expect(options.to).toBe("/oscar");
    expect(options.search).toEqual({ session: "abc" });
  });

  it("keeps every search param, not only the session", () => {
    const thrown = thrownBy({ pin: "run:r1", work: "notes" }) as { options: { search: unknown } };
    expect(thrown.options.search).toEqual({ pin: "run:r1", work: "notes" });
  });

  it("lands on /oscar with the search in a real router", async () => {
    const root = createRootRoute();
    const copilot = createRoute({
      getParentRoute: () => root,
      path: "/copilot",
      beforeLoad: beforeLoad as never,
    });
    const oscar = createRoute({ getParentRoute: () => root, path: "/oscar" });
    const router = createRouter({
      routeTree: root.addChildren([copilot, oscar]),
      history: createMemoryHistory({ initialEntries: [`/copilot?session=${SESSION}&work=notes`] }),
    });
    await router.load();
    expect(router.state.location.pathname).toBe("/oscar");
    expect(router.state.location.search).toEqual({ session: SESSION, work: "notes" });
  });
});

describe("the Oscar page", () => {
  it("is the file route /oscar", () => {
    const src = readFileSync(join(process.cwd(), "src/routes/oscar.tsx"), "utf8");
    expect(src).toContain('createFileRoute("/oscar")');
  });

  it("the sidebar and the phone tab bar link to /oscar", () => {
    const shell = readFileSync(join(process.cwd(), "src/components/app-shell.tsx"), "utf8");
    const bar = readFileSync(join(process.cwd(), "src/components/mobile-tab-bar.tsx"), "utf8");
    expect(shell).toContain('to: "/oscar"');
    expect(shell).not.toContain('"/copilot"');
    expect(bar).toContain('to="/oscar"');
  });

  it("the installed app starts on /oscar", () => {
    const manifest = JSON.parse(
      readFileSync(join(process.cwd(), "public/manifest.webmanifest"), "utf8"),
    ) as { start_url: string };
    expect(manifest.start_url).toBe("/oscar");
  });
});

// The hire wizard's login section for a personal template: one of the
// member's own logins for the template's alternatives, optional ones, and
// the consent -- and the hire body's login part they make.
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { getMock, connectOpen, seen } = vi.hoisted(() => ({
  getMock: vi.fn(),
  connectOpen: vi.fn(),
  seen: {
    current: null as null | {
      ready: boolean;
      body: () => unknown;
      frameToolKeys: () => string[];
    },
  },
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { get: getMock, post: vi.fn() } };
});
vi.mock("@/components/connections/connect-dialog", () => ({
  ConnectDialog: ({ integration, open }: { integration: string; open: boolean }) => {
    if (open) connectOpen(integration);
    return open ? <div>connect-dialog:{integration}</div> : null;
  },
}));

import { TemplateLoginFields, useTemplateLogins } from "@/components/personal-template-logins";
import type { PersonalTemplateDTO } from "@/lib/hooks";

const EMAIL = {
  integration: "email",
  label: "Email",
  kind: "credential",
  provider: null,
  credentialType: "mail_account",
  available: true,
};
const base: PersonalTemplateDTO = {
  capaId: "c1",
  name: "mail",
  label: "Mail helper",
  summary: "Triages mail",
  hireToken: "tok1",
  grants: { tools: ["email"], skills: [] },
  agent: { name: "Mia", roleTitle: "", mission: "", triggers: [] },
  connectionsAny: [EMAIL],
  connectionsOptional: [],
};
const LOGIN = {
  id: "l1",
  kind: "credential",
  integration: "email",
  provider: null,
  credentialType: "mail_account",
  accountLabel: "ada@x",
  owner: "me",
  status: "ok",
};
const CONSENT = /let this assistant use my account/i;

let mine: unknown[];

beforeEach(() => {
  getMock.mockReset();
  connectOpen.mockReset();
  seen.current = null;
  mine = [LOGIN];
  getMock.mockImplementation((path: string) =>
    Promise.resolve(path === "/connections/mine" ? mine : []),
  );
});

function Harness({ template, admin }: { template: PersonalTemplateDTO; admin?: boolean }) {
  const logins = useTemplateLogins(template, admin);
  seen.current = logins;
  return <TemplateLoginFields logins={logins} />;
}

function renderFields(tpl: PersonalTemplateDTO = base, admin = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ui = (t: PersonalTemplateDTO) => (
    <QueryClientProvider client={client}>
      <Harness template={t} admin={admin} />
    </QueryClientProvider>
  );
  const view = render(ui(tpl));
  return { rerender: (t: PersonalTemplateDTO) => view.rerender(ui(t)) };
}

describe("TemplateLoginFields", () => {
  it("is ready with a chosen own login and consent, and names that login", async () => {
    renderFields();
    fireEvent.click(await screen.findByLabelText(/ada@x/));
    expect(seen.current?.ready).toBe(false);
    fireEvent.click(screen.getByLabelText(CONSENT));
    expect(seen.current?.ready).toBe(true);
    expect(seen.current?.body()).toEqual({
      connection: { integration: "email", credentialId: "l1" },
      optionalConnections: [],
    });
  });

  it("names an OAuth login as oauthConnectionId", async () => {
    mine = [
      {
        ...LOGIN,
        id: "o1",
        kind: "oauth",
        integration: "microsoft365",
        provider: "microsoft",
        accountLabel: "ada@ms",
        status: "active",
      },
    ];
    renderFields({
      ...base,
      connectionsAny: [
        { ...EMAIL, integration: "microsoft365", kind: "oauth", provider: "microsoft" },
      ],
    });
    fireEvent.click(await screen.findByLabelText(/ada@ms/));
    expect(seen.current?.body()).toMatchObject({
      connection: { integration: "microsoft365", oauthConnectionId: "o1" },
    });
  });

  it("is not ready until a login is chosen", async () => {
    mine = [LOGIN, { ...LOGIN, id: "l2", accountLabel: "bob@x" }];
    renderFields();
    fireEvent.click(await screen.findByLabelText(CONSENT));
    expect(seen.current?.ready).toBe(false);
  });

  it("does not offer a failed login", async () => {
    mine = [{ ...LOGIN, status: "failed" }];
    renderFields();
    expect(await screen.findByRole("button", { name: /connect a new one/i })).toBeInTheDocument();
    expect(screen.queryByLabelText(/ada@x/)).toBeNull();
  });

  it("marks an unavailable alternative and preselects the only available one", async () => {
    renderFields({
      ...base,
      connectionsAny: [
        { ...EMAIL, available: false },
        { ...EMAIL, integration: "gmail", label: "Gmail", kind: "oauth", provider: "google" },
      ],
    });
    expect(await screen.findByLabelText(/^Email/)).toBeDisabled();
    expect(screen.getByText(/not available/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/^Gmail/)).toBeChecked();
  });

  it("offers connecting a new login when the member has none", async () => {
    mine = [];
    renderFields();
    fireEvent.click(await screen.findByRole("button", { name: /connect a new one/i }));
    expect(await screen.findByText("connect-dialog:email")).toBeInTheDocument();
  });

  it("adds a ticked optional login", async () => {
    mine = [LOGIN, { ...LOGIN, id: "n1", integration: "notes", accountLabel: "notes@x" }];
    renderFields({
      ...base,
      connectionsOptional: [{ ...EMAIL, integration: "notes", label: "Notes" }],
    });
    fireEvent.click(await screen.findByLabelText(/ada@x/));
    fireEvent.click(screen.getByLabelText(/^Notes/));
    fireEvent.click(await screen.findByLabelText(/notes@x/));
    fireEvent.click(screen.getByLabelText(CONSENT));
    expect(seen.current?.ready).toBe(true);
    expect(seen.current?.body()).toMatchObject({
      optionalConnections: [{ integration: "notes", credentialId: "n1" }],
    });
  });

  it("is not ready once the chosen alternative became unavailable", async () => {
    const view = renderFields();
    fireEvent.click(await screen.findByLabelText(/ada@x/));
    fireEvent.click(screen.getByLabelText(CONSENT));
    expect(seen.current?.ready).toBe(true);
    view.rerender({ ...base, connectionsAny: [{ ...EMAIL, available: false }] });
    expect(seen.current?.ready).toBe(false);
  });

  it("starts consent over for a new offer", async () => {
    const view = renderFields();
    fireEvent.click(await screen.findByLabelText(/ada@x/));
    fireEvent.click(screen.getByLabelText(CONSENT));
    view.rerender({ ...base, hireToken: "tok2" });
    expect(screen.getByLabelText(CONSENT)).not.toBeChecked();
  });

  it("asks only consent for a template with grants and no login", async () => {
    renderFields({ ...base, connectionsAny: [] });
    fireEvent.click(await screen.findByLabelText(CONSENT));
    expect(screen.queryByRole("button", { name: /connect a new one/i })).toBeNull();
    expect(seen.current?.ready).toBe(true);
    expect(getMock).not.toHaveBeenCalledWith("/connections/mine");
  });

  it("does not offer a service the organisation has not installed", async () => {
    renderFields({
      ...base,
      connectionsAny: [
        { ...EMAIL, toolKey: "email_tools", installed: true },
        {
          ...EMAIL,
          integration: "google_workspace",
          label: "google_workspace",
          kind: "",
          available: false,
          installed: false,
          toolKey: "",
        },
      ],
    });
    expect(await screen.findByLabelText(/ada@x/)).toBeInTheDocument();
    expect(screen.queryByText("google_workspace")).toBeNull();
    expect(screen.queryByText(/not available/i)).toBeNull();
  });

  it("lets an administrator pick an installed service the personal frame lacks", async () => {
    const offFrame = { ...EMAIL, available: false, installed: true, toolKey: "email_tools" };
    renderFields({ ...base, connectionsAny: [offFrame] }, true);
    fireEvent.click(await screen.findByLabelText(/ada@x/));
    fireEvent.click(screen.getByLabelText(CONSENT));
    expect(seen.current?.ready).toBe(true);
    // The wizard adds this to the personal frame before the hire.
    expect(seen.current?.frameToolKeys()).toEqual(["email_tools"]);
  });

  it("does not let a member pick a service outside the personal frame", async () => {
    const offFrame = { ...EMAIL, available: false, installed: true, toolKey: "email_tools" };
    renderFields({ ...base, connectionsAny: [offFrame] });
    expect(await screen.findByText(/none of the logins/i)).toBeInTheDocument();
    expect(seen.current?.ready).toBe(false);
  });
});

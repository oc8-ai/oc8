// The hire wizard's login section for a personal template: a tile per
// service, each with a dropdown of logins -- the person's own first, then the
// organisation's enabled for their personal department -- and the hire
// body's login part it makes. Choosing the login is the consent.
import "./setup";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { seen, state } = vi.hoisted(() => ({
  seen: {
    current: null as null | {
      ready: boolean;
      body: () => unknown;
      frameToolKeys: () => string[];
    },
  },
  state: { mine: [] as unknown[], org: [] as unknown[] },
}));

vi.mock("@/lib/governance-hooks", () => ({ useMay: () => () => true }));
vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return { ...actual, useMyConnections: () => ({ data: state.mine }) };
});
vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return { ...actual, useCredentials: () => ({ data: state.org }) };
});
vi.mock("@/components/connections/connect-dialog", () => ({
  ConnectDialog: ({ integration, open }: { integration: string; open: boolean }) =>
    open ? <div>connect-dialog:{integration}</div> : null,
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
  installed: true,
  toolKey: "email_tools",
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
const MINE = {
  id: "l1",
  kind: "credential",
  integration: "email",
  provider: null,
  credentialType: "mail_account",
  accountLabel: "ada@x",
  owner: "me",
  status: "ok",
};
const ORG_ALL = {
  id: "o1",
  name: "info@company",
  credentialType: "mail_account",
  allDepartments: true,
  departmentIds: [],
};
const ORG_ELSEWHERE = {
  id: "o2",
  name: "sales@company",
  credentialType: "mail_account",
  allDepartments: false,
  departmentIds: ["d-sales"],
};

beforeEach(() => {
  seen.current = null;
  state.mine = [MINE];
  state.org = [ORG_ALL, ORG_ELSEWHERE];
});

function Harness({ template, admin }: { template: PersonalTemplateDTO; admin?: boolean }) {
  const logins = useTemplateLogins(template, admin);
  seen.current = logins;
  return <TemplateLoginFields logins={logins} departmentId="p1" />;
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

function openLogins(service = /Login for Email/) {
  const trigger = screen.getByRole("combobox", { name: service });
  trigger.focus();
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
}

describe("TemplateLoginFields", () => {
  it("is ready once a login is chosen, without a consent tick", () => {
    renderFields();
    expect(seen.current?.ready).toBe(false);
    expect(screen.queryByText(/consent/i)).toBeNull();
    openLogins();
    fireEvent.click(screen.getByRole("option", { name: /ada@x/ }));
    expect(seen.current?.ready).toBe(true);
    expect(seen.current?.body()).toEqual({
      connection: { integration: "email", credentialId: "l1" },
      optionalConnections: [],
    });
  });

  it("lists the own login first, then organisation logins enabled for the department, tagged", () => {
    renderFields();
    openLogins();
    const options = screen.getAllByRole("option").map((o) => o.textContent ?? "");
    expect(options[0]).toMatch(/ada@x.*Mine/);
    expect(options[1]).toMatch(/info@company.*Organisation/);
    // Enabled for another department only: not offered here.
    expect(options.some((o) => o.includes("sales@company"))).toBe(false);
    expect(options[options.length - 1]).toMatch(/Connect a new one/);
  });

  it("binds an organisation login the department has enabled", () => {
    renderFields();
    openLogins();
    fireEvent.click(screen.getByRole("option", { name: /info@company/ }));
    expect(seen.current?.ready).toBe(true);
    expect(seen.current?.body()).toMatchObject({
      connection: { integration: "email", credentialId: "o1" },
    });
  });

  it("names an OAuth login as oauthConnectionId", () => {
    state.mine = [
      {
        ...MINE,
        id: "g1",
        kind: "oauth",
        integration: "google_workspace",
        provider: "google",
        credentialType: null,
        accountLabel: "ada@gmail",
        status: "active",
      },
    ];
    renderFields({
      ...base,
      connectionsAny: [
        {
          ...EMAIL,
          integration: "google_workspace",
          label: "Google",
          kind: "oauth",
          provider: "google",
          credentialType: null,
        },
      ],
    });
    openLogins(/Login for Google/);
    fireEvent.click(screen.getByRole("option", { name: /ada@gmail/ }));
    expect(seen.current?.body()).toMatchObject({
      connection: { integration: "google_workspace", oauthConnectionId: "g1" },
    });
  });

  it("does not offer a failed own login", () => {
    state.mine = [{ ...MINE, status: "failed" }];
    renderFields();
    openLogins();
    expect(screen.queryByRole("option", { name: /ada@x/ })).toBeNull();
  });

  it("opens the connect dialog for a new login", () => {
    renderFields();
    openLogins();
    fireEvent.click(screen.getByRole("option", { name: /Connect a new one/ }));
    expect(screen.getByText("connect-dialog:email")).toBeInTheDocument();
  });

  it("shows a tile per service and the dropdown only on the chosen one", () => {
    renderFields({
      ...base,
      connectionsAny: [
        EMAIL,
        { ...EMAIL, integration: "ms", label: "Microsoft 365", toolKey: "ms_tools" },
      ],
    });
    expect(screen.queryByRole("combobox")).toBeNull();
    fireEvent.click(screen.getByLabelText(/Microsoft 365/));
    expect(screen.getByRole("combobox", { name: /Login for Microsoft 365/ })).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: /Login for Email/ })).toBeNull();
  });

  it("adds a ticked optional login", () => {
    renderFields({
      ...base,
      connectionsOptional: [
        { ...EMAIL, integration: "notes", label: "Notes", toolKey: "notes_tools" },
      ],
    });
    openLogins();
    fireEvent.click(screen.getByRole("option", { name: /ada@x/ }));
    fireEvent.click(screen.getByLabelText(/^Notes/));
    expect(seen.current?.ready).toBe(false);
    openLogins(/Login for Notes/);
    fireEvent.click(screen.getByRole("option", { name: /info@company/ }));
    expect(seen.current?.ready).toBe(true);
    expect(seen.current?.body()).toMatchObject({
      optionalConnections: [{ integration: "notes", credentialId: "o1" }],
    });
  });

  it("is not ready once the chosen service became unavailable", () => {
    const view = renderFields();
    openLogins();
    fireEvent.click(screen.getByRole("option", { name: /ada@x/ }));
    expect(seen.current?.ready).toBe(true);
    view.rerender({ ...base, connectionsAny: [{ ...EMAIL, available: false }] });
    expect(seen.current?.ready).toBe(false);
  });

  it("starts over for a new offer", () => {
    const view = renderFields();
    openLogins();
    fireEvent.click(screen.getByRole("option", { name: /ada@x/ }));
    view.rerender({ ...base, hireToken: "tok2" });
    expect(seen.current?.ready).toBe(false);
  });

  it("is ready at once for a template that needs no login", () => {
    renderFields({ ...base, connectionsAny: [] });
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(seen.current?.ready).toBe(true);
  });

  it("does not offer a service the organisation has not installed", () => {
    renderFields({
      ...base,
      connectionsAny: [
        EMAIL,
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
    expect(screen.queryByText("google_workspace")).toBeNull();
    expect(screen.queryByText(/not available/i)).toBeNull();
  });

  it("lets an administrator pick an installed service the personal frame lacks", () => {
    renderFields({ ...base, connectionsAny: [{ ...EMAIL, available: false }] }, true);
    openLogins();
    fireEvent.click(screen.getByRole("option", { name: /ada@x/ }));
    expect(seen.current?.ready).toBe(true);
    expect(seen.current?.frameToolKeys()).toEqual(["email_tools"]);
  });

  it("lets several alternatives be ticked when the template allows it", () => {
    state.mine = [MINE, { ...MINE, id: "l2", credentialType: "chat_bot", accountLabel: "bot@x" }];
    const CHAT = {
      ...EMAIL,
      integration: "chat",
      label: "Chat",
      credentialType: "chat_bot",
      toolKey: "chat_tools",
    };
    renderFields({ ...base, connectionsAny: [EMAIL, CHAT], connectionsSeveral: true });
    // Tiles to tick, not a choice of one; nothing is chosen for the person.
    expect(screen.queryByRole("radio")).toBeNull();
    expect(seen.current?.ready).toBe(false);
    fireEvent.click(screen.getByRole("checkbox", { name: /Chat/ }));
    openLogins(/Login for Chat/);
    fireEvent.click(screen.getByRole("option", { name: /bot@x/ }));
    expect(seen.current?.ready).toBe(true);
    expect(seen.current?.body()).toEqual({
      connection: { integration: "chat", credentialId: "l2" },
      optionalConnections: [],
    });
    // A second one is bound too, and the hire waits for its login.
    fireEvent.click(screen.getByRole("checkbox", { name: /Email/ }));
    expect(seen.current?.ready).toBe(false);
    openLogins(/Login for Email/);
    fireEvent.click(screen.getByRole("option", { name: /ada@x/ }));
    expect(seen.current?.body()).toEqual({
      connection: { integration: "email", credentialId: "l1" },
      optionalConnections: [{ integration: "chat", credentialId: "l2" }],
    });
    // Unticked again, it is no longer part of the hire.
    fireEvent.click(screen.getByRole("checkbox", { name: /Chat/ }));
    expect(seen.current?.body()).toEqual({
      connection: { integration: "email", credentialId: "l1" },
      optionalConnections: [],
    });
  });

  it("does not let a member pick a service outside the personal frame", () => {
    renderFields({ ...base, connectionsAny: [{ ...EMAIL, available: false }] });
    expect(screen.getByText(/none of the logins/i)).toBeInTheDocument();
    expect(seen.current?.ready).toBe(false);
  });
});

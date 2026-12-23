// A login's `access_list` (entries with a level each) and the switch above it,
// in every form that creates or edits a login.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { type ReactNode, useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "@/lib/i18n";

const { get, post, patch, toastError } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  toastError: vi.fn(),
}));

vi.mock("sonner", () => ({ toast: { error: toastError, success: vi.fn() } }));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, fetchSystemIcon: () => Promise.resolve(null), api: { get, post, patch } };
});
vi.mock("@/lib/governance-hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/governance-hooks")>();
  return { ...actual, useMay: () => () => true };
});

import { CredentialPicker } from "@/components/credential-picker";
import { AccessListInput } from "@/components/connections/access-list-input";
import { CredentialAssistant } from "@/components/connections/credential-assistant";
import { LoginFieldInput } from "@/components/connections/login-field-input";
import { initialLoginValues } from "@/components/connections/login-fields";
import {
  CreateCredentialDialog,
  OrganisationCredentials,
} from "@/components/connections/organisation-credentials";
import { PluginSetupFields } from "@/components/plugin-setup-fields";
import { SystemConnectDialog } from "@/components/systems/system-connect-dialog";
import { ApiError } from "@/lib/api";
import type { Integration } from "@/lib/connections";
import type { CredentialTypeFieldDTO, PluginSetupSpec } from "@/lib/hooks";
import type { SystemEntry } from "@/lib/systems";

const BLANK = { default: "", placeholder: "", help: "", required: false };

const AREAS: CredentialTypeFieldDTO = {
  ...BLANK,
  key: "areas",
  label: "Areas",
  label_translations: { de: "Bereiche" },
  kind: "access_list",
  names_account: false,
  shown_when: { field: "access", any_of: ["direct"] },
  levels: [
    { key: "read", label: "Read", label_translations: { de: "Lesen" } },
    { key: "write", label: "Read and change", label_translations: { de: "Lesen und ändern" } },
  ],
  entries: [
    {
      key: "contacts",
      label: "Contacts",
      label_translations: { de: "Kontakte" },
      help: "People and companies",
      help_translations: { de: "Personen und Firmen" },
    },
    { key: "sales", label: "Sales", help: "" },
  ],
  preselect: '{"contacts":"read"}',
};
const FIELDS: CredentialTypeFieldDTO[] = [
  { ...BLANK, key: "user", label: "User", kind: "text", required: true },
  { ...BLANK, key: "secret", label: "Secret", kind: "password", required: true },
  {
    ...BLANK,
    key: "access",
    label: "Access through",
    kind: "select",
    required: true,
    options: ["module", "direct"],
    option_labels: { module: "The add-on", direct: "Directly" },
    option_labels_translations: { module: { de: "Das Zusatzmodul" }, direct: { de: "Direkt" } },
    default: "module",
    preselect: "direct",
    names_account: false,
  },
  AREAS,
];
const TYPE = {
  name: "crm_login",
  displayName: "CRM",
  displayNameTranslations: {},
  fields: FIELDS,
};
const INTEGRATION: Integration = {
  name: "crm",
  label: "CRM",
  summary: "",
  toolKey: "crm",
  kind: "credential",
  provider: null,
  credentialType: "crm_login",
  credentialFields: FIELDS,
  available: true,
  capaId: "c1",
};
const SYSTEM: SystemEntry = {
  name: "crm",
  label: "CRM",
  summary: "",
  summaryTranslations: {},
  category: "crm",
  kind: "credential",
  toolKey: "crm",
  credentialType: "crm_login",
  credentialFields: FIELDS,
  installed: true,
  enabled: true,
  capaId: null,
  connectVia: "window",
  scopes: { agent: null, department: null, org: null },
  connectedScope: null,
  connectedCredentialId: null,
};

let stored: Record<string, unknown> = {};

function wrap(node: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <LanguageProvider>{node}</LanguageProvider>
    </QueryClientProvider>,
  );
}

const select = (name: string) => screen.getByRole("combobox", { name }) as HTMLSelectElement;
const choose = (name: string, value: string) =>
  fireEvent.change(select(name), { target: { value } });
const type = (label: string | RegExp, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const refusal = (code: string, field: string) =>
  new ApiError("refused", 422, { detail: { code, field } });

beforeEach(() => {
  for (const mock of [get, post, patch, toastError]) mock.mockReset();
  window.localStorage.removeItem("oc8-lang");
  stored = {};
  get.mockImplementation(async (path: string) => {
    if (path === "/credential-types") return [TYPE];
    if (path.startsWith("/connections/credentials/")) return { fieldValues: stored };
    if (path.startsWith("/credentials"))
      return [{ id: "l1", name: "Main", credentialType: "crm_login", fieldValues: stored }];
    return [];
  });
  post.mockResolvedValue({ ok: true, id: "new" });
  patch.mockResolvedValue({});
});

describe("AccessListInput", () => {
  function Harness({
    initial = "",
    onValue = () => {},
    disabled,
    field = AREAS,
  }: {
    field?: CredentialTypeFieldDTO;
    initial?: string;
    onValue?: (value: string) => void;
    disabled?: boolean;
  }) {
    const [value, setValue] = useState(initial);
    return (
      <LanguageProvider>
        <AccessListInput
          field={field}
          value={value}
          disabled={disabled}
          onChange={(next) => {
            setValue(next);
            onValue(next);
          }}
        />
      </LanguageProvider>
    );
  }
  const add = () => fireEvent.click(screen.getByRole("button", { name: "Add" }));

  it("is a group named by the field, each row's select named by its entry", () => {
    render(<Harness initial='{"contacts":"write"}' />);
    const group = within(screen.getByRole("group", { name: "Areas" }));
    const contacts = group.getByRole("combobox", { name: "Contacts" }) as HTMLSelectElement;
    expect(contacts.value).toBe("write");
    expect(contacts).toHaveAccessibleDescription("People and companies");
    expect(Array.from(contacts.options, (o) => o.textContent)).toEqual([
      "No access",
      "Read",
      "Read and change",
    ]);
    expect(select("Sales").value).toBe("");
  });

  it("sends sorted entries, drops one set to No access, and sends nothing for none", () => {
    const onValue = vi.fn();
    render(<Harness initial='{"sales":"read"}' onValue={onValue} />);
    choose("Contacts", "write");
    expect(onValue).toHaveBeenLastCalledWith('{"contacts":"write","sales":"read"}');
    choose("Sales", "");
    expect(onValue).toHaveBeenLastCalledWith('{"contacts":"write"}');
    choose("Contacts", "");
    expect(onValue).toHaveBeenLastCalledWith("");
  });

  it("keeps an unknown entry and an unknown level", () => {
    const onValue = vi.fn();
    render(<Harness initial='{"contacts":"admin","x_custom.item":"read"}' onValue={onValue} />);
    expect(select("Contacts").value).toBe("admin");
    const other = within(screen.getByRole("group", { name: "Other" }));
    expect(
      (other.getByRole("combobox", { name: "x_custom.item" }) as HTMLSelectElement).value,
    ).toBe("read");
    choose("Sales", "read");
    expect(onValue).toHaveBeenLastCalledWith(
      '{"contacts":"admin","sales":"read","x_custom.item":"read"}',
    );
  });

  it("keeps a row under Other when set to No access, so it can be undone", () => {
    const onValue = vi.fn();
    render(<Harness initial='{"x_a":"read"}' onValue={onValue} />);
    choose("x_a", "");
    expect(onValue).toHaveBeenLastCalledWith("");
    choose("x_a", "write");
    expect(onValue).toHaveBeenLastCalledWith('{"x_a":"write"}');
  });

  it("adds a trimmed name with its level, by button and by Enter", () => {
    const onValue = vi.fn();
    render(<Harness onValue={onValue} />);
    type("Technical name", "  x_a.b ");
    choose("Level for the new name", "write");
    add();
    expect(onValue).toHaveBeenLastCalledWith('{"x_a.b":"write"}');
    const name = screen.getByLabelText("Technical name");
    expect(name).toHaveValue("");
    expect(name).toHaveFocus();
    type("Technical name", "x_c");
    fireEvent.keyDown(name, { key: "Enter" });
    expect(onValue).toHaveBeenLastCalledWith('{"x_a.b":"write","x_c":"read"}');
  });

  it("explains a name it cannot take instead of sending it", () => {
    const onValue = vi.fn();
    render(<Harness initial='{"x_a":"read"}' onValue={onValue} />);
    const name = screen.getByLabelText("Technical name");
    for (const [bad, why] of [
      ["", /enter a name/i],
      ["Sale Order", /lower-case letters/i],
      ["a..b", /lower-case letters/i],
      ["a".repeat(129), /128 characters/i],
      ["x_a", /already in the list/i],
      ["contacts", /already in the list/i],
    ] as const) {
      type("Technical name", bad);
      expect(screen.queryByRole("alert")).toBeNull();
      add();
      expect(screen.getByRole("alert")).toHaveTextContent(why);
      expect(name).toHaveAttribute("aria-invalid", "true");
      expect(name).toHaveAccessibleDescription(why);
      type("Technical name", `${bad}?`);
    }
    expect(onValue).not.toHaveBeenCalled();
  });

  it("says a typed name still has to be added", () => {
    render(<Harness />);
    expect(screen.queryByText(/not in the list yet/i)).toBeNull();
    type("Technical name", "x_a");
    expect(screen.getByText(/not in the list yet/i)).toBeInTheDocument();
  });

  it("takes at most 200 entries, declared ones included", () => {
    const full = JSON.stringify(
      Object.fromEntries(Array.from({ length: 200 }, (_, i) => [`x_${i}`, "read"])),
    );
    const onValue = vi.fn();
    const { container } = render(<Harness initial={full} onValue={onValue} />);
    // Plain DOM queries: by role or label they take seconds over 200 rows.
    const contacts = container.querySelector("select") as HTMLSelectElement;
    fireEvent.change(contacts, { target: { value: "read" } });
    expect(screen.getByText(/at most 200/i)).toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText("Technical name"), { target: { value: "x_new" } });
    fireEvent.click(screen.getByText("Add"));
    expect(screen.getByText(/at most 200/i)).toBeInTheDocument();
    expect(onValue).not.toHaveBeenCalled();
  });

  it.each(["{broken", "[1]", "null", '"x"', '{"contacts":1}'])(
    "shows no access and says so for a stored value it cannot read: %s",
    (damaged) => {
      const onValue = vi.fn();
      render(<Harness initial={damaged} onValue={onValue} />);
      expect(screen.getByRole("alert")).toHaveTextContent(/could not be read/i);
      expect(select("Contacts").value).toBe("");
      expect(onValue).not.toHaveBeenCalled();
      choose("Sales", "read");
      expect(onValue).toHaveBeenLastCalledWith('{"sales":"read"}');
      expect(screen.queryByRole("alert")).toBeNull();
    },
  );

  describe("while nothing is chosen", () => {
    const suggest = () => screen.queryByRole("button", { name: "Use the suggested selection" });
    const hint = () => screen.queryByText(/nothing is allowed until/i);

    it("says so and fills in the suggestion only when asked", () => {
      const onValue = vi.fn();
      render(<Harness onValue={onValue} />);
      expect(hint()).toBeInTheDocument();
      expect(screen.getByRole("group", { name: "Areas" })).toHaveAccessibleDescription(
        /nothing is allowed until/i,
      );
      expect(onValue).not.toHaveBeenCalled();
      // A plain button: reached by Tab, and it does not send the form.
      expect(suggest()).toHaveAttribute("type", "button");
      suggest()!.focus();
      fireEvent.click(suggest()!);
      expect(onValue).toHaveBeenCalledExactlyOnceWith('{"contacts":"read"}');
      expect(select("Contacts").value).toBe("read");
      expect(hint()).toBeNull();
      expect(suggest()).toBeNull();
      // The button is gone: the focus goes to what it filled in.
      expect(select("Contacts")).toHaveFocus();
    });

    it("comes back when the last entry is taken away", () => {
      render(<Harness initial='{"contacts":"read"}' />);
      expect(hint()).toBeNull();
      choose("Contacts", "");
      expect(hint()).toBeInTheDocument();
    });

    it.each(["", undefined, "{broken", "{}"])("offers no button for preselect %s", (preselect) => {
      render(<Harness field={{ ...AREAS, preselect }} />);
      expect(hint()).toBeInTheDocument();
      expect(suggest()).toBeNull();
    });

    it("stays quiet while disabled", () => {
      render(<Harness disabled />);
      expect(hint()).toBeNull();
      expect(suggest()).toBeNull();
    });

    it("speaks German", () => {
      window.localStorage.setItem("oc8-lang", "de");
      render(<Harness />);
      expect(screen.getByText(/ist nichts erlaubt/)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Vorschlag übernehmen" })).toBeInTheDocument();
    });
  });

  it("disables every control", () => {
    render(<Harness disabled initial='{"x_a":"read"}' />);
    for (const control of [...screen.getAllByRole("combobox"), ...screen.getAllByRole("button")])
      expect(control).toBeDisabled();
    expect(screen.getByLabelText("Technical name")).toBeDisabled();
  });

  it("speaks German", () => {
    window.localStorage.setItem("oc8-lang", "de");
    render(<Harness />);
    expect(screen.getByRole("group", { name: "Bereiche" })).toBeInTheDocument();
    expect(Array.from(select("Kontakte").options, (o) => o.textContent)).toEqual([
      "Kein Zugriff",
      "Lesen",
      "Lesen und ändern",
    ]);
    expect(screen.getByText("Personen und Firmen")).toBeInTheDocument();
  });
});

describe("a select with option_labels", () => {
  const field = FIELDS[2];
  const texts = () =>
    Array.from((screen.getByRole("combobox") as HTMLSelectElement).options, (o) => [
      o.value,
      o.textContent,
    ]);

  it("shows the labels and sends the raw value", () => {
    const onChange = vi.fn();
    wrap(<LoginFieldInput field={field} value="module" onChange={onChange} />);
    expect(texts()).toEqual([
      ["module", "The add-on"],
      ["direct", "Directly"],
    ]);
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "direct" } });
    expect(onChange).toHaveBeenLastCalledWith("direct");
  });

  it("shows them in German, in a setup form too", () => {
    window.localStorage.setItem("oc8-lang", "de");
    const { unmount } = wrap(<LoginFieldInput field={field} value="module" onChange={vi.fn()} />);
    const german = [
      ["module", "Das Zusatzmodul"],
      ["direct", "Direkt"],
    ];
    expect(texts()).toEqual(german);
    unmount();
    const setup = {
      title: "T",
      description: "",
      submit_label: "Go",
      fields: [{ ...field, option_labels_translations: undefined }],
      translations: { fields: { access: { option_labels: field.option_labels_translations } } },
    } as PluginSetupSpec;
    wrap(<PluginSetupFields setup={setup} values={{}} onChange={vi.fn()} />);
    expect(texts()).toEqual(german);
  });
});

describe("a new login", () => {
  const PRESELECTED = { access: "direct", areas: '{"contacts":"read"}' };

  it("starts with the preselection, else the default", () => {
    expect(initialLoginValues(FIELDS)).toEqual(PRESELECTED);
    expect(initialLoginValues([{ ...FIELDS[2], preselect: "" }])).toEqual({ access: "module" });
  });

  const forms: [string, () => ReactNode, () => void, string][] = [
    [
      "the login assistant",
      () => <CredentialAssistant integration={INTEGRATION} owner="me" onDone={vi.fn()} />,
      () => fireEvent.click(screen.getByRole("button", { name: "Save" })),
      "/connections/credentials",
    ],
    [
      "the login picker",
      () => <CredentialPicker credentialType="crm_login" value="" onChange={vi.fn()} createOnly />,
      () => fireEvent.click(screen.getByRole("button", { name: "Save" })),
      "/credentials",
    ],
    [
      "the organisation's form",
      () => <CreateCredentialDialog open onOpenChange={vi.fn()} types={[TYPE]} />,
      () => fireEvent.click(screen.getByRole("button", { name: "Create" })),
      "/credentials",
    ],
    [
      "the system window",
      () => (
        <SystemConnectDialog
          open
          onOpenChange={vi.fn()}
          system={SYSTEM}
          context={{ agentId: "a1" }}
          defaultScope="agent"
        />
      ),
      () => fireEvent.click(screen.getByRole("button", { name: "Test connection" })),
      "/systems/check",
    ],
  ];

  async function fillIn(form: () => ReactNode) {
    wrap(form());
    await screen.findByRole("group", { name: "Areas" });
    type(/^User/, "anna");
    type(/^Secret/, "s3");
    const name = screen.queryByLabelText(/^Name/);
    if (name) fireEvent.change(name, { target: { value: "Mine" } });
  }

  it.each(forms)("in %s sends what it shows and what is changed", async (_n, form, send, path) => {
    await fillIn(form);
    expect(select("Contacts").value).toBe("read");
    choose("Sales", "write");
    send();
    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(post.mock.calls[0][0]).toBe(path);
    expect(post.mock.calls[0][1].fieldValues).toEqual({
      user: "anna",
      secret: "s3",
      access: "direct",
      areas: '{"contacts":"read","sales":"write"}',
    });
  });

  it.each(forms)("in %s keeps the areas out of any label", async (_n, form) => {
    await fillIn(form);
    expect(screen.getByRole("group", { name: "Areas" }).closest("label")).toBeNull();
  });

  it.each(forms)("in %s hides the areas for the other choice, keeping them", async (_n, form) => {
    await fillIn(form);
    choose("Sales", "write");
    fireEvent.change(screen.getByLabelText(/^Access through/), { target: { value: "module" } });
    expect(screen.queryByRole("group", { name: "Areas" })).toBeNull();
    fireEvent.change(screen.getByLabelText(/^Access through/), { target: { value: "direct" } });
    expect(select("Sales").value).toBe("write");
  });

  it.each(forms)("in %s names the field the server refused", async (_n, form, send) => {
    const shown = () =>
      JSON.stringify(toastError.mock.calls) + (document.body.textContent as string);
    await fillIn(form);
    post.mockRejectedValue(refusal("credential_access_list", "areas"));
    send();
    await waitFor(() => expect(shown()).toMatch(/Areas: a name or a level/));
    post.mockRejectedValue(refusal("credential_select_option", "access"));
    send();
    await waitFor(() => expect(shown()).toMatch(/Access through: this choice/));
  });

  it("created from a setup form stays out of that form's label too", async () => {
    const setup = {
      title: "T",
      description: "",
      submit_label: "Go",
      fields: [
        {
          ...BLANK,
          key: "login",
          label: "Login",
          kind: "credential",
          credential_type: "crm_login",
        },
      ],
    } as PluginSetupSpec;
    wrap(<PluginSetupFields setup={setup} values={{}} onChange={vi.fn()} />);
    await screen.findByRole("option", { name: "Main" });
    expect(screen.getByRole("combobox", { name: "Login" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Create new" }));
    expect(screen.getByRole("group", { name: "Areas" }).closest("label")).toBeNull();
  });

  it("starts over when another type is chosen", async () => {
    const other = {
      ...TYPE,
      name: "other",
      displayName: "Else",
      fields: [{ ...BLANK, key: "access", label: "Way", kind: "select" as const, options: ["x"] }],
    };
    wrap(<CreateCredentialDialog open onOpenChange={vi.fn()} types={[TYPE, other]} />);
    type(/^Name/, "Mine");
    type("Type", "other");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(post.mock.calls[0][1].fieldValues).toEqual({});
  });
});

describe("editing a login", () => {
  const editors: [string, () => Promise<void>][] = [
    [
      "the login assistant",
      async () => {
        wrap(
          <CredentialAssistant
            integration={INTEGRATION}
            owner="me"
            editCredentialId="l1"
            onDone={vi.fn()}
          />,
        );
        await screen.findByLabelText(/^User/);
      },
    ],
    [
      "the organisation's form",
      async () => {
        wrap(<OrganisationCredentials embedded />);
        await waitFor(() => expect(get).toHaveBeenCalledWith("/credential-types"));
        fireEvent.click(await screen.findByRole("button", { name: "Edit Main" }));
        await screen.findByLabelText(/^User/);
      },
    ],
  ];
  const save = async () => {
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patch).toHaveBeenCalled());
    return patch.mock.calls[0][1].fieldValues as Record<string, string>;
  };

  it.each(editors)("in %s never applies the preselection", async (_n, open) => {
    stored = { user: "anna" };
    await open();
    const access = screen.getByLabelText(/^Access through/) as HTMLSelectElement;
    expect(access.value).toBe("module");
    fireEvent.change(access, { target: { value: "direct" } });
    expect(select("Contacts").value).toBe("");
    expect(select("Sales").value).toBe("");
  });

  it.each(editors)("in %s keeps an unknown entry through a save", async (_n, open) => {
    stored = { user: "anna", access: "direct", areas: '{"x_a":"read"}' };
    await open();
    expect(select("x_a").value).toBe("read");
    choose("Sales", "read");
    expect((await save()).areas).toBe('{"sales":"read","x_a":"read"}');
  });

  // The server judges every list it is sent, so an untouched odd one would
  // block a new password or a changed user.
  it.each(editors)("in %s does not send back a list nobody changed", async (_n, open) => {
    stored = { user: "anna", access: "direct", areas: "{broken" };
    await open();
    expect(screen.getByRole("alert")).toHaveTextContent(/could not be read/i);
    type(/^User/, "berta");
    const sent = await save();
    expect(sent.user).toBe("berta");
    expect(sent).not.toHaveProperty("areas");
  });

  it("asks for the password again for the user, not for the switch or the areas", async () => {
    stored = { user: "anna", access: "direct", areas: '{"contacts":"read"}' };
    await editors[0][1]();
    const again = () => screen.queryByText(/enter the password again/i);
    const check = screen.getByRole("button", { name: "Check connection" });
    choose("Contacts", "write");
    fireEvent.change(screen.getByLabelText(/^Access through/), { target: { value: "module" } });
    expect(again()).toBeNull();
    expect(check).toBeEnabled();
    fireEvent.click(check);
    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(post.mock.calls[0][1]).toMatchObject({
      credentialId: "l1",
      fieldValues: { access: "module", areas: '{"contacts":"write"}' },
    });
    type(/^User/, "berta");
    expect(again()).toBeInTheDocument();
    expect(check).toBeDisabled();
  });

  it.each(editors)("in %s names the field the server refused", async (_n, open) => {
    stored = { user: "anna", access: "direct" };
    await open();
    patch.mockRejectedValue(refusal("credential_access_list", "areas"));
    await save();
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(expect.stringMatching(/^Areas: a name or a level/)),
    );
  });
});

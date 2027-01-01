import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ReturnError } from "@/components/connections/return-error";
import { returnErrorText } from "@/components/connections/texts";
import { OAUTH_ERROR_CODES } from "@/lib/connections";
import { LanguageProvider } from "@/lib/i18n";

const integrations = vi.fn();
const start = vi.fn();
const check = vi.fn();
const create = vi.fn();
const may = vi.fn();
const capaIcon = vi.fn();
const toastError = vi.fn();
const mine = vi.fn();
const checkState = { pending: false };

vi.mock("sonner", () => ({ toast: { error: (m: string) => toastError(m), success: vi.fn() } }));
vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return { ...actual, useCapaIcon: (id: string) => capaIcon(id) };
});

vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return {
    ...actual,
    useIntegrations: () => integrations(),
    useMyConnections: () => mine(),
    useStartOAuth: () => ({ mutateAsync: start, isPending: false }),
    useCheckCredential: () => ({ mutateAsync: check, isPending: checkState.pending }),
    useCreateCredentialConnection: () => ({ mutateAsync: create, isPending: false }),
    useUpdateOrganisationCredential: () => ({ mutateAsync: vi.fn(), isPending: false }),
  };
});
vi.mock("@/lib/governance-hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/governance-hooks")>();
  return { ...actual, useMay: () => may };
});

import { ConnectDialog } from "@/components/connections/connect-dialog";

const MS = {
  name: "microsoft365",
  label: "Microsoft 365",
  summary: "",
  toolKey: "microsoft365",
  kind: "oauth",
  provider: "microsoft",
  credentialType: null,
  credentialFields: [],
  available: true,
  capaId: "c1",
};
const ODOO = {
  name: "odoo_mcp",
  label: "Odoo",
  summary: "",
  toolKey: "odoo",
  kind: "credential",
  provider: null,
  credentialType: "odoo_login",
  available: true,
  capaId: "c2",
  credentialFields: [
    { key: "url", label: "Odoo URL", kind: "url" },
    { key: "username", label: "Odoo user (login)", kind: "text" },
    {
      key: "password",
      label: "Odoo password or API key",
      kind: "password",
      label_translations: { de: "Odoo-Passwort oder API-Schlüssel" },
    },
  ],
};

function renderDialog(integration: string, redirect = vi.fn(), preselect?: "teams_chats") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <LanguageProvider>
        <ConnectDialog
          integration={integration}
          open
          onOpenChange={vi.fn()}
          redirect={redirect}
          preselect={preselect}
        />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  return redirect;
}

describe("ConnectDialog", () => {
  beforeEach(() => {
    mine.mockReturnValue({ data: [] });
    integrations.mockReturnValue({ data: [MS, ODOO], isLoading: false });
    may.mockReturnValue(false);
    capaIcon.mockReturnValue({ data: null });
    toastError.mockReset();
    start.mockReset();
    check.mockReset();
    create.mockReset();
  });
  afterEach(() => window.localStorage.removeItem("oc8-lang"));

  it.each([MS, ODOO])("offers no login of one's own to a blocked system ($name)", (one) => {
    integrations.mockReturnValue({ data: [{ ...one, blocked: true }], isLoading: false });
    renderDialog(one.name);
    expect(screen.getByText(/do not allow personal logins/)).toHaveTextContent(one.label);
    expect(screen.queryByText(/Oscar may read/)).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
    // Only the one that closes it.
    expect(screen.getAllByRole("button")).toHaveLength(1);
  });

  it("goes on taking the organisation's login to a blocked system", () => {
    may.mockReturnValue(true);
    integrations.mockReturnValue({ data: [{ ...ODOO, blocked: true }], isLoading: false });
    renderDialog("odoo_mcp");
    expect(screen.getByText(/do not allow personal logins/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "For the organisation" }));
    expect(screen.queryByText(/do not allow personal logins/)).toBeNull();
    expect(screen.getByLabelText("Odoo URL")).toBeInTheDocument();
  });

  it("signs a member in with Microsoft for themselves, in German", async () => {
    window.localStorage.setItem("oc8-lang", "de");
    start.mockResolvedValue({ authorizationUrl: "https://login.microsoftonline.com/x" });
    const redirect = renderDialog("microsoft365");
    // German appears after the language provider's mount effect: findBy first.
    expect(await screen.findByText("Microsoft 365 verbinden")).toBeInTheDocument();
    expect(screen.getByText(/E-Mails in Outlook lesen, sortieren und senden/)).toBeInTheDocument();
    expect(screen.queryByText("Für die Organisation")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Mit Microsoft anmelden" }));
    await waitFor(() =>
      expect(redirect).toHaveBeenCalledWith("https://login.microsoftonline.com/x"),
    );
    expect(start).toHaveBeenCalledWith({ provider: "microsoft", owner: "me" });
  });

  it("asks for an opt-in permission only when it is switched on", async () => {
    const TEAMS = {
      key: "teams_as_me",
      label: "Teams as me",
      help: "Also read and write Teams as you.",
      scopes: ["Chat.ReadWrite"],
    };
    integrations.mockReturnValue({ data: [{ ...MS, scopeOptions: [TEAMS] }], isLoading: false });
    start.mockResolvedValue({ authorizationUrl: "https://x" });
    renderDialog("microsoft365");
    const box = screen.getByRole("checkbox", { name: /Teams as me/ });
    expect(box).not.toBeChecked();
    fireEvent.click(box);
    fireEvent.click(screen.getByRole("button", { name: "Sign in with Microsoft" }));
    await waitFor(() =>
      expect(start).toHaveBeenCalledWith({
        provider: "microsoft",
        owner: "me",
        scopeOptions: ["teams_as_me"],
      }),
    );
  });

  it("keeps an opt-in permission the current sign-in holds ticked on reconnect", async () => {
    const TEAMS = {
      key: "teams_as_me",
      label: "Teams as me",
      help: "",
      scopes: ["Chat.ReadWrite", "ChannelMessage.Send"],
    };
    const signIn = {
      id: "o1",
      kind: "oauth",
      provider: "microsoft",
      owner: "me",
      status: "active",
      scopes: ["User.Read", "chat.readwrite", "ChannelMessage.Send"],
    };
    integrations.mockReturnValue({ data: [{ ...MS, scopeOptions: [TEAMS] }], isLoading: false });
    mine.mockReturnValue({ data: [signIn] });
    start.mockResolvedValue({ authorizationUrl: "https://x" });
    renderDialog("microsoft365");
    expect(screen.getByRole("checkbox", { name: /Teams as me/ })).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Sign in with Microsoft" }));
    await waitFor(() =>
      expect(start).toHaveBeenCalledWith({
        provider: "microsoft",
        owner: "me",
        scopeOptions: ["teams_as_me"],
      }),
    );
  });

  it("leaves it off when the current sign-in lacks one of its permissions", () => {
    const TEAMS = {
      key: "teams_as_me",
      label: "Teams as me",
      help: "",
      scopes: ["Chat.ReadWrite", "ChannelMessage.Send"],
    };
    integrations.mockReturnValue({ data: [{ ...MS, scopeOptions: [TEAMS] }], isLoading: false });
    mine.mockReturnValue({
      data: [
        {
          id: "o1",
          kind: "oauth",
          provider: "microsoft",
          owner: "me",
          status: "active",
          scopes: ["Chat.ReadWrite"],
        },
      ],
    });
    renderDialog("microsoft365");
    expect(screen.getByRole("checkbox", { name: /Teams as me/ })).not.toBeChecked();
  });

  describe("opened to add the chats", () => {
    const option = (key: string, label: string, scope: string) => ({
      key,
      label,
      help: "",
      scopes: [scope],
    });
    const TEAMS = option("teams_as_me", "Teams as me", "Chat.ReadWrite");
    const CHATS = option("teams_chats", "Teams chats", "Chat.ReadBasic");
    const offer = (...scopeOptions: object[]) =>
      integrations.mockReturnValue({ data: [{ ...MS, scopeOptions }], isLoading: false });
    const signIn = () =>
      fireEvent.click(screen.getByRole("button", { name: /^(Sign in with|Mit) Microsoft/ }));
    const REFUSED = /without the tick|ohne das Häkchen/;

    beforeEach(() => start.mockResolvedValue({ authorizationUrl: "https://x" }));

    it("has that permission ticked, and no other", async () => {
      offer(TEAMS, CHATS);
      renderDialog("microsoft365", undefined, "teams_chats");
      expect(screen.getByRole("checkbox", { name: /Teams chats/ })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: /Teams as me/ })).not.toBeChecked();
      // The person goes on themselves.
      expect(start).not.toHaveBeenCalled();
      signIn();
      await waitFor(() =>
        expect(start).toHaveBeenCalledWith({
          provider: "microsoft",
          owner: "me",
          scopeOptions: ["teams_chats"],
        }),
      );
    });

    it("lets it be unticked", async () => {
      offer(CHATS);
      renderDialog("microsoft365", undefined, "teams_chats");
      fireEvent.click(screen.getByRole("checkbox", { name: /Teams chats/ }));
      expect(screen.getByRole("checkbox", { name: /Teams chats/ })).not.toBeChecked();
      signIn();
      await waitFor(() =>
        expect(start).toHaveBeenCalledWith({ provider: "microsoft", owner: "me" }),
      );
    });

    it("is as before when it is opened any other way", () => {
      offer(TEAMS, CHATS);
      renderDialog("microsoft365");
      for (const box of screen.getAllByRole("checkbox")) expect(box).not.toBeChecked();
      expect(screen.queryByText(REFUSED)).not.toBeInTheDocument();
    });

    it.each([
      [
        "en",
        "Signing in with this can fail if your company's Microsoft administrator does not allow it. Then sign in without the tick. Your mails and appointments go on as before.",
      ],
      [
        "de",
        "Die Anmeldung damit kann fehlschlagen, wenn die Microsoft-Administration deiner Firma es nicht erlaubt. Melde dich dann ohne das Häkchen an. Deine Mails und Termine laufen weiter wie bisher.",
      ],
    ] as const)("says what to do when Microsoft refuses it (%s)", async (lang, text) => {
      window.localStorage.setItem("oc8-lang", lang);
      offer(CHATS);
      renderDialog("microsoft365", undefined, "teams_chats");
      expect(await screen.findByText(text)).toBeInTheDocument();
    });

    it("says nothing of it at the organisation's sign-in", () => {
      may.mockReturnValue(true);
      offer(CHATS);
      renderDialog("microsoft365", undefined, "teams_chats");
      fireEvent.click(screen.getByLabelText("For the organisation"));
      expect(screen.queryByText(REFUSED)).not.toBeInTheDocument();
    });
  });

  it("offers no opt-in permission for the organisation's sign-in", async () => {
    may.mockReturnValue(true);
    const TEAMS = {
      key: "teams_as_me",
      label: "Teams as me",
      help: "",
      scopes: ["Chat.ReadWrite"],
    };
    integrations.mockReturnValue({ data: [{ ...MS, scopeOptions: [TEAMS] }], isLoading: false });
    start.mockResolvedValue({ authorizationUrl: "https://x" });
    renderDialog("microsoft365");
    fireEvent.click(screen.getByRole("checkbox", { name: /Teams as me/ }));
    fireEvent.click(screen.getByLabelText("For the organisation"));
    expect(screen.queryByRole("checkbox", { name: /Teams as me/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Sign in with Microsoft" }));
    await waitFor(() =>
      expect(start).toHaveBeenCalledWith({ provider: "microsoft", owner: "organisation" }),
    );
  });

  it("says what Oscar may do with one's own access, and nothing of it for the organisation's", () => {
    may.mockReturnValue(true);
    const said = /From now on Oscar may read .* changes nothing without your yes/;
    const unknown = {
      name: "zz_unknown",
      label: "Zz Unknown",
      summary: "",
      toolKey: "zz_unknown",
      kind: "credential",
      provider: null,
      credentialType: "zz_unknown_login",
      available: true,
      capaId: "c3",
      credentialFields: [{ key: "url", label: "URL", kind: "url" }],
    };
    integrations.mockReturnValue({ data: [unknown], isLoading: false });
    renderDialog("zz_unknown");
    expect(screen.getByText(said)).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("For the organisation"));
    expect(screen.queryByText(said)).toBeNull();
  });

  it("lets an admin connect for the organisation", async () => {
    may.mockReturnValue(true);
    start.mockResolvedValue({ authorizationUrl: "https://x" });
    renderDialog("microsoft365");
    fireEvent.click(screen.getByLabelText("For the organisation"));
    fireEvent.click(screen.getByRole("button", { name: "Sign in with Microsoft" }));
    await waitFor(() =>
      expect(start).toHaveBeenCalledWith({ provider: "microsoft", owner: "organisation" }),
    );
  });

  it("explains where a value is and turns a wrong login into words", async () => {
    window.localStorage.setItem("oc8-lang", "de");
    check.mockResolvedValue({ ok: false, reason: "auth", detail: "Access Denied" });
    renderDialog("odoo_mcp");
    fireEvent.click((await screen.findAllByText("Wo finde ich das?"))[2]);
    expect(
      screen.getByText(/Mein Profil → Kontosicherheit → Neuer API-Schlüssel/),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Odoo-Passwort oder API-Schlüssel"), {
      target: { value: "nope" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Verbindung prüfen" }));
    expect(
      await screen.findByText("Benutzername oder API-Schlüssel stimmen nicht."),
    ).toBeInTheDocument();
    expect(check).toHaveBeenCalledWith({
      integration: "odoo_mcp",
      fieldValues: expect.objectContaining({ password: "nope" }),
    });
  });

  it("saves a member's own login", async () => {
    create.mockResolvedValue({});
    renderDialog("odoo_mcp");
    fireEvent.change(screen.getByLabelText("Odoo URL"), {
      target: { value: "https://odoo.acme.de" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(create).toHaveBeenCalledWith({
        integration: "odoo_mcp",
        owner: "me",
        fieldValues: expect.objectContaining({ url: "https://odoo.acme.de" }),
      }),
    );
  });

  it("names a new login as the person asks", async () => {
    create.mockResolvedValue({});
    renderDialog("odoo_mcp");
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "  Odoo – sales " } });
    fireEvent.change(screen.getByLabelText("Odoo URL"), {
      target: { value: "https://odoo.acme.de" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(create).toHaveBeenCalledWith(expect.objectContaining({ name: "Odoo – sales" })),
    );
  });
});

describe("credential assistant required fields", () => {
  const REQUIRED_ODOO = {
    ...ODOO,
    credentialFields: [
      {
        key: "url",
        label: "Odoo URL",
        kind: "url",
        required: true,
        // What the pack once shipped: it looked like a value already filled in.
        placeholder: "http://host.docker.internal:1000",
      },
      { key: "database", label: "Database", kind: "text", required: true, default: "main" },
      { key: "password", label: "API key", kind: "password", required: true },
    ],
  };

  beforeEach(() => {
    mine.mockReturnValue({ data: [] });
    integrations.mockReturnValue({ data: [MS, REQUIRED_ODOO], isLoading: false });
    may.mockReturnValue(false);
    capaIcon.mockReturnValue({ data: null });
    toastError.mockReset();
    create.mockReset();
  });

  it("credential assistant blocks saving a login without its required address", async () => {
    create.mockResolvedValue({});
    renderDialog("odoo_mcp");
    const url = screen.getByLabelText("Odoo URL") as HTMLInputElement;
    expect(url.value).toBe("");
    expect(url.placeholder).toBe("https://your-company.example.com");
    expect(url).toBeRequired();
    expect(url).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByText("Odoo URL").querySelector("[data-required-mark]")).not.toBeNull();

    fireEvent.change(screen.getByLabelText("API key"), { target: { value: "secret" } });
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    fireEvent.submit(save.closest("form") as HTMLFormElement);
    expect(create).not.toHaveBeenCalled();

    fireEvent.change(url, { target: { value: "https://odoo.acme.de" } });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() =>
      expect(create).toHaveBeenCalledWith({
        integration: "odoo_mcp",
        owner: "me",
        fieldValues: { url: "https://odoo.acme.de", database: "main", password: "secret" },
      }),
    );
  });

  it("check is disabled while a url has no scheme", async () => {
    check.mockResolvedValue({ ok: true });
    renderDialog("odoo_mcp");
    fireEvent.change(screen.getByLabelText("API key"), { target: { value: "secret" } });
    const checkButton = screen.getByRole("button", { name: "Check connection" });
    // A required address still empty: nothing to check yet, as Save.
    expect(checkButton).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Odoo URL"), { target: { value: "firma.odoo.com" } });
    expect(checkButton).toBeDisabled();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Odoo URL"), {
      target: { value: "https://firma.odoo.com" },
    });
    expect(checkButton).toBeEnabled();
    fireEvent.click(checkButton);
    await waitFor(() => expect(check).toHaveBeenCalled());
    expect(check.mock.calls[0][0]).not.toHaveProperty("credentialId");
  });

  it("shows that the check is running", () => {
    checkState.pending = true;
    try {
      renderDialog("odoo_mcp");
      const running = screen.getByRole("button", { name: "Checking…" });
      expect(running).toBeDisabled();
      expect(running).toHaveAttribute("aria-busy", "true");
    } finally {
      checkState.pending = false;
    }
  });

  it("marks the fields a refused save names", async () => {
    const { ApiError } = await import("@/lib/api");
    create.mockRejectedValue(
      new ApiError("incomplete", 422, {
        detail: { code: "credential_incomplete", missing: ["url"] },
      }),
    );
    renderDialog("odoo_mcp");
    fireEvent.change(screen.getByLabelText("Odoo URL"), {
      target: { value: "https://odoo.acme.de" },
    });
    fireEvent.change(screen.getByLabelText("API key"), { target: { value: "secret" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Odoo is incomplete: Odoo URL missing",
    );
    expect(screen.getByLabelText("Odoo URL")).toHaveAttribute("aria-invalid", "true");
    expect(toastError).not.toHaveBeenCalled();
  });
});

describe("returnErrorText", () => {
  it("has a distinct German and English text for every error code", () => {
    for (const code of OAUTH_ERROR_CODES) {
      const en = returnErrorText(code, (e) => e);
      const de = returnErrorText(code, (_e, d) => d);
      expect(en.length).toBeGreaterThan(10);
      expect(de.length).toBeGreaterThan(10);
      expect(de).not.toMatch(/\b(Sie|Ihr|Ihre|Ihren|Ihrem|Ihrer|Ihnen)\b/);
    }
    expect(returnErrorText("access_denied", (e) => e)).not.toBe(
      returnErrorText("tenant_mismatch", (e) => e),
    );
  });

  it("shows the admin-consent link for the IT administrator", () => {
    render(
      <LanguageProvider>
        <ReturnError
          code="admin_consent_required"
          adminConsentUrl="https://login.microsoftonline.com/consent"
        />
      </LanguageProvider>,
    );
    expect(
      screen.getByDisplayValue("https://login.microsoftonline.com/consent"),
    ).toBeInTheDocument();
  });
});

describe("ConnectDialog fix round 1", () => {
  beforeEach(() => {
    mine.mockReturnValue({ data: [] });
    integrations.mockReturnValue({ data: [MS, ODOO], isLoading: false });
    may.mockReturnValue(false);
    capaIcon.mockReturnValue({ data: null });
    toastError.mockReset();
    start.mockReset();
    create.mockReset();
    check.mockReset();
  });

  it("announces the check's outcome as a toast as well", async () => {
    check.mockResolvedValue({ ok: false, reason: "auth", detail: null });
    renderDialog("odoo_mcp");
    fireEvent.click(await screen.findByRole("button", { name: "Check connection" }));
    await screen.findByRole("status");
    expect(toastError).toHaveBeenCalledWith("The username or API key is not correct.");
  });

  it("never prints the raw check detail", async () => {
    check.mockResolvedValue({ ok: false, reason: "invalid", detail: "SECRET-BACKEND-TEXT" });
    renderDialog("odoo_mcp");
    fireEvent.click(await screen.findByRole("button", { name: "Check connection" }));
    await screen.findByRole("status");
    expect(screen.queryByText(/SECRET-BACKEND-TEXT/)).not.toBeInTheDocument();
  });

  it("does not toast raw error messages", async () => {
    create.mockRejectedValue(new Error("SECRET-BACKEND-TEXT"));
    renderDialog("odoo_mcp");
    fireEvent.click(await screen.findByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(toastError.mock.calls[0][0]).not.toMatch(/SECRET-BACKEND-TEXT/);
  });

  it("falls back to 'me' when the permission disappears", async () => {
    may.mockReturnValue(true);
    start.mockResolvedValue({ authorizationUrl: "https://x" });
    const qc = new QueryClient();
    const ui = () => (
      <QueryClientProvider client={qc}>
        <LanguageProvider>
          <ConnectDialog
            integration="microsoft365"
            open
            onOpenChange={vi.fn()}
            defaultOwner="organisation"
            redirect={vi.fn()}
          />
        </LanguageProvider>
      </QueryClientProvider>
    );
    const { rerender } = render(ui());
    may.mockReturnValue(false);
    rerender(ui());
    fireEvent.click(screen.getByRole("button", { name: "Sign in with Microsoft" }));
    await waitFor(() => expect(start).toHaveBeenCalledWith({ provider: "microsoft", owner: "me" }));
  });

  it("honours defaultOwner when permissions load after mount", async () => {
    start.mockResolvedValue({ authorizationUrl: "https://x" });
    const qc = new QueryClient();
    const ui = () => (
      <QueryClientProvider client={qc}>
        <LanguageProvider>
          <ConnectDialog
            integration="microsoft365"
            open
            onOpenChange={vi.fn()}
            defaultOwner="organisation"
            redirect={vi.fn()}
          />
        </LanguageProvider>
      </QueryClientProvider>
    );
    const { rerender } = render(ui());
    may.mockReturnValue(true);
    rerender(ui());
    fireEvent.click(screen.getByRole("button", { name: "Sign in with Microsoft" }));
    await waitFor(() =>
      expect(start).toHaveBeenCalledWith({ provider: "microsoft", owner: "organisation" }),
    );
  });

  it("shows the capa's own icon when it has one", () => {
    capaIcon.mockReturnValue({ data: "blob:icon" });
    const { container } = render(
      <QueryClientProvider client={new QueryClient()}>
        <LanguageProvider>
          <ConnectDialog integration="microsoft365" open onOpenChange={vi.fn()} />
        </LanguageProvider>
      </QueryClientProvider>,
    );
    expect(capaIcon).toHaveBeenCalledWith("c1");
    expect(document.body.querySelector('img[src="blob:icon"]')).not.toBeNull();
    expect(container).toBeTruthy();
  });

  it("has a localized description and a real error state", async () => {
    window.localStorage.setItem("oc8-lang", "de");
    renderDialog("microsoft365");
    expect(await screen.findByText("E-Mails, Kalender und Dateien")).toBeInTheDocument();
    window.localStorage.removeItem("oc8-lang");
  });

  it("shows an error, not 'not available', when loading fails", () => {
    integrations.mockReturnValue({ data: undefined, isLoading: false, isError: true });
    renderDialog("microsoft365");
    expect(screen.queryByText(/not available yet/)).not.toBeInTheDocument();
    expect(screen.getByText(/could not be loaded/)).toBeInTheDocument();
  });
});

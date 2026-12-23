// An app login that signs in with a certificate oc8 generates: the setup form
// sends the chosen sign-in method explicitly, warns before an existing
// client-secret login is switched, shows the public certificate after the
// first submit and verifies it by submitting again.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AppLogin, DiscoveredCapa } from "@/lib/hooks";
import { LanguageProvider } from "@/lib/i18n";

const configureMock = vi.fn();
const testMock = vi.fn();
let oauthConnections: { id: string; provider: string; grantType: string }[] = [];
const { toastError, toastSuccess } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
}));
vi.mock("sonner", () => ({ toast: { error: toastError, success: toastSuccess } }));

vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useConfigurePlugin: () => ({ mutateAsync: configureMock, isPending: false }),
    useTestMcpConnectionById: () => ({ mutateAsync: testMock, isPending: false }),
    useDepartments: () => ({ data: { items: [] } }),
    useCredentials: () => ({ data: [] }),
    useCredentialTypes: () => ({ data: [] }),
    useCreateCredential: () => ({ mutateAsync: vi.fn(), isPending: false }),
  };
});
vi.mock("@/lib/knowledge-connector-hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/knowledge-connector-hooks")>();
  return { ...actual, useOAuthConnections: () => ({ data: oauthConnections }) };
});

const releases = { checking: false, warning: null };
vi.mock("@/components/data-rights/use-setup-releases", () => ({
  useSetupReleases: () => releases,
}));

import { CapaSetupDialog } from "@/components/capa-setup-dialog";
import { CertificatePanel } from "@/components/connections/certificate-panel";

const PEM = "-----BEGIN CERTIFICATE-----\nMIIBpublic\n-----END CERTIFICATE-----\n";

const PENDING: AppLogin = {
  id: "o1",
  provider: "microsoft",
  accountLabel: "app-client-id",
  status: "needs_reauth",
  grantType: "client_certificate",
  certificatePem: PEM,
  certificateThumbprint: "AB12CD",
  certificateThumbprintS256: "s256-value",
  certificateExpiresAt: "2028-12-04T00:00:00+00:00",
};

const PLUGIN = {
  name: "Office",
  databaseId: "p1",
  setup: {
    title: "Connect Office",
    description: "",
    submit_label: "Save & test",
    oauth_provision: { provider: "microsoft" },
    fields: [
      {
        key: "auth_method",
        label: "Sign-in method",
        kind: "select",
        required: false,
        default: "",
        options: ["certificate", "client_secret"],
      },
    ],
    mcp: { connection_key: "primary" },
  },
} as unknown as DiscoveredCapa;

function renderDialog() {
  const onClose = vi.fn();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <LanguageProvider>
        <CapaSetupDialog plugin={PLUGIN} onClose={onClose} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  return onClose;
}

describe("CertificatePanel", () => {
  beforeEach(() => window.localStorage.setItem("oc8-lang", "en"));

  it("shows the public certificate, its thumbprints and the upload copy", () => {
    const onVerify = vi.fn();
    render(
      <LanguageProvider>
        <CertificatePanel login={PENDING} onVerify={onVerify} verifying={false} />
      </LanguageProvider>,
    );
    expect(
      screen.getByText(
        "Upload this certificate to your app registration (Certificates & secrets).",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/MIIBpublic/)).toBeInTheDocument();
    expect(screen.getByText("AB12CD")).toBeInTheDocument();
    expect(screen.getByText("s256-value")).toBeInTheDocument();
    expect(screen.queryByText(/PRIVATE KEY/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Verify" }));
    expect(onVerify).toHaveBeenCalled();
  });

  it("releases the download's object URL only after the click has run", () => {
    vi.useFakeTimers();
    const create = vi.fn(() => "blob:cert");
    const revoke = vi.fn();
    Object.assign(URL, { createObjectURL: create, revokeObjectURL: revoke });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {
      // The browser may still be reading the URL when click() returns.
      expect(revoke).not.toHaveBeenCalled();
    });
    try {
      render(
        <LanguageProvider>
          <CertificatePanel login={PENDING} onVerify={vi.fn()} verifying={false} />
        </LanguageProvider>,
      );
      fireEvent.click(screen.getByRole("button", { name: "Download .cer" }));
      expect(click).toHaveBeenCalled();
      expect(revoke).not.toHaveBeenCalled();
      vi.runAllTimers();
      expect(revoke).toHaveBeenCalledWith("blob:cert");
    } finally {
      click.mockRestore();
      vi.useRealTimers();
    }
  });

  it("speaks German", () => {
    window.localStorage.setItem("oc8-lang", "de");
    render(
      <LanguageProvider>
        <CertificatePanel login={PENDING} onVerify={vi.fn()} verifying={false} />
      </LanguageProvider>,
    );
    expect(
      screen.getByText(
        "Lade dieses Zertifikat in deiner App-Registrierung hoch (Zertifikate & Geheimnisse).",
      ),
    ).toBeInTheDocument();
  });
});

const client = new QueryClient();
const Dialog = () => (
  <QueryClientProvider client={client}>
    <LanguageProvider>
      <CapaSetupDialog plugin={PLUGIN} onClose={() => {}} />
    </LanguageProvider>
  </QueryClientProvider>
);

describe("CapaSetupDialog with a certificate app login", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "en");
    configureMock.mockReset();
    testMock.mockReset();
    toastError.mockReset();
    oauthConnections = [];
  });

  it("does not verify while it is still being checked what saving would withdraw", async () => {
    configureMock.mockResolvedValueOnce({ connectionId: "c1", appLogin: PENDING });
    const { rerender } = render(<Dialog />);
    fireEvent.click(screen.getByRole("button", { name: "Save & test" }));
    expect(await screen.findByRole("button", { name: "Verify" })).toBeEnabled();
    releases.checking = true;
    try {
      rerender(<Dialog />);
      const verify = screen.getByRole("button", { name: /^Verify/ });
      expect(verify).toBeDisabled();
      fireEvent.click(verify);
      expect(configureMock).toHaveBeenCalledTimes(1);
    } finally {
      releases.checking = false;
    }
  });

  it("sends the sign-in method it shows, then generates, shows and verifies", async () => {
    configureMock.mockResolvedValueOnce({ connectionId: "c1", appLogin: PENDING });
    configureMock.mockResolvedValueOnce({
      connectionId: "c1",
      appLogin: { ...PENDING, status: "active" },
    });
    testMock.mockResolvedValue({ connected: true });
    const onClose = renderDialog();

    fireEvent.click(screen.getByRole("button", { name: "Save & test" }));
    expect(await screen.findByTestId("certificate-panel")).toBeInTheDocument();
    expect(configureMock).toHaveBeenLastCalledWith({ auth_method: "certificate" });
    // Nothing can sign in yet: the tools are not tested and the dialog stays.
    expect(testMock).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Verify" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(configureMock).toHaveBeenCalledTimes(2);
    expect(testMock).toHaveBeenCalled();
  });

  it("warns before an existing client-secret login is switched to a certificate", () => {
    oauthConnections = [{ id: "o1", provider: "microsoft", grantType: "client_credentials" }];
    renderDialog();
    expect(
      screen.getByText("This connection stops working until the certificate is verified."),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "client_secret" } });
    expect(
      screen.queryByText("This connection stops working until the certificate is verified."),
    ).not.toBeInTheDocument();
  });

  it("warns in German too", () => {
    window.localStorage.setItem("oc8-lang", "de");
    oauthConnections = [{ id: "o1", provider: "microsoft", grantType: "client_credentials" }];
    renderDialog();
    expect(
      screen.getByText(
        "Diese Verbindung funktioniert erst wieder, wenn das Zertifikat bestätigt ist.",
      ),
    ).toBeInTheDocument();
  });
});

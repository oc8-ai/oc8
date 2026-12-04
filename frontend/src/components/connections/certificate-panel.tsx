// The public certificate of an app login that signs in with a certificate oc8
// generated: shown for upload to the app registration, then verified by
// signing in with it. Only the PUBLIC half ever reaches the browser; the
// private key stays in oc8's secret store. Product-neutral: driven by the
// login's grant type, never by a provider name.
import { Copy, Download, KeyRound } from "lucide-react";
import { toast } from "sonner";
import type { AppLogin } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** The grant type of a login that signs in with a certificate. */
export const CERTIFICATE_GRANT = "client_certificate";
/** The setup value core's provisioning reads to pick the sign-in method
 *  (`oauth/provisioning.py`), and the option that asks for a certificate. */
export const AUTH_METHOD_FIELD = "auth_method";
export const AUTH_METHOD_CERTIFICATE = "certificate";

/** A certificate login that has not been proven yet: the panel is due. */
export function awaitsCertificate(login: AppLogin | null | undefined): login is AppLogin {
  return (
    !!login &&
    login.grantType === CERTIFICATE_GRANT &&
    login.status !== "active" &&
    !!login.certificatePem
  );
}

export function CertificatePanel({
  login,
  onVerify,
  verifying,
}: {
  login: AppLogin;
  onVerify: () => void;
  verifying: boolean;
}) {
  const t = useT();
  const pem = login.certificatePem ?? "";
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(pem);
      toast.success(t("Certificate copied.", "Zertifikat kopiert."));
    } catch {
      toast.error(t("Could not copy.", "Kopieren nicht möglich."));
    }
  };
  const download = () => {
    const url = URL.createObjectURL(new Blob([pem], { type: "application/x-pem-file" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `oc8-${login.accountLabel || "app"}.cer`;
    link.click();
    URL.revokeObjectURL(url);
  };
  return (
    <section
      data-testid="certificate-panel"
      className="space-y-3 rounded-md border border-primary/30 bg-primary/5 p-3 text-xs"
    >
      <p className="flex items-start gap-1.5 text-sm text-foreground">
        <KeyRound className="mt-0.5 h-4 w-4 shrink-0 text-primary" />
        {t(
          "Upload this certificate to your app registration (Certificates & secrets).",
          "Lade dieses Zertifikat in deiner App-Registrierung hoch (Zertifikate & Geheimnisse).",
        )}
      </p>
      <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-all rounded border border-border bg-background/60 p-2 font-mono text-[10px] leading-tight">
        {pem}
      </pre>
      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          onClick={copy}
          className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 hover:border-primary/50 hover:text-primary"
        >
          <Copy className="h-3 w-3" />
          {t("Copy", "Kopieren")}
        </button>
        <button
          type="button"
          onClick={download}
          className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 hover:border-primary/50 hover:text-primary"
        >
          <Download className="h-3 w-3" />
          {t("Download .cer", ".cer herunterladen")}
        </button>
      </div>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-muted-foreground">
        <dt>{t("Thumbprint (SHA-1)", "Fingerabdruck (SHA-1)")}</dt>
        <dd className="break-all font-mono text-foreground">
          {login.certificateThumbprint ?? "—"}
        </dd>
        <dt>{t("Thumbprint (SHA-256)", "Fingerabdruck (SHA-256)")}</dt>
        <dd className="break-all font-mono text-foreground">
          {login.certificateThumbprintS256 ?? "—"}
        </dd>
        <dt>{t("Expires", "Läuft ab")}</dt>
        <dd className="text-foreground">
          {login.certificateExpiresAt
            ? new Date(login.certificateExpiresAt).toLocaleDateString()
            : "—"}
        </dd>
      </dl>
      <div className="flex items-center justify-between gap-2">
        <p className="text-muted-foreground">
          {t(
            "Once it is uploaded, verify it: oc8 signs in with it once.",
            "Sobald es hochgeladen ist, bestätige es: oc8 meldet sich einmal damit an.",
          )}
        </p>
        <button
          type="button"
          onClick={onVerify}
          disabled={verifying}
          className="shrink-0 rounded-md bg-primary px-3 py-1.5 font-medium text-primary-foreground disabled:opacity-40"
        >
          {verifying ? t("Verifying…", "Wird bestätigt…") : t("Verify", "Bestätigen")}
        </button>
      </div>
    </section>
  );
}

/** Shown before an existing client-secret login is switched to a certificate. */
export function CertificateSwitchWarning() {
  const t = useT();
  return (
    <p
      role="alert"
      className="rounded-md border border-[color:var(--status-warning)]/40 bg-[color:var(--status-warning)]/10 px-3 py-2 text-xs text-[color:var(--status-warning)]"
    >
      {t(
        "This connection stops working until the certificate is verified.",
        "Diese Verbindung funktioniert erst wieder, wenn das Zertifikat bestätigt ist.",
      )}
    </p>
  );
}

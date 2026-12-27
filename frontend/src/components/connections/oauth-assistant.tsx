import { Check } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import {
  type Connection,
  type Integration,
  type Owner,
  type ScopeOption,
  type TEAMS_CHATS,
  useMyConnections,
  useStartOAuth,
} from "@/lib/connections";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import { benefits, providerName, startErrorText } from "./texts";

const BUTTON =
  "inline-flex min-h-11 items-center rounded-md bg-primary px-4 text-sm font-medium text-primary-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:opacity-50";

export function OAuthAssistant({
  integration,
  owner,
  preselect,
  redirect = (url: string) => window.location.assign(url),
}: {
  integration: Integration;
  owner: Owner;
  /** Ticked from the start: the permission the person came here to add. */
  preselect?: typeof TEAMS_CHATS;
  redirect?: (url: string) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const start = useStartOAuth();
  const provider = integration.provider ?? "microsoft";
  const name = providerName(provider);
  // A person's own permissions ("as me"): never on the organisation's sign-in.
  const options = owner === "me" ? (integration.scopeOptions ?? []) : [];
  // Off by default: an extra permission may need an administrator's consent,
  // and a plain sign-in must never depend on it. A reconnect starts with the
  // options the person's current sign-in already holds, so connecting again
  // never drops one silently.
  const { data: mine = [] } = useMyConnections(options.length > 0);
  const [touched, setTouched] = useState<Record<string, boolean>>({});
  const isOn = (option: ScopeOption) =>
    touched[option.key] ?? (option.key === preselect || heldAlready(option, mine, provider));
  const toggle = (key: string, on: boolean) => setTouched((now) => ({ ...now, [key]: on }));

  // Only what is on screen: a box ticked before switching to the
  // organisation's sign-in is not sent.
  const picked = options.filter(isOn).map((option) => option.key);

  const signIn = async () => {
    try {
      const { authorizationUrl } = await start.mutateAsync(
        picked.length ? { provider, owner, scopeOptions: picked } : { provider, owner },
      );
      redirect(authorizationUrl);
    } catch (err) {
      toast.error(startErrorText(err, t));
    }
  };

  return (
    <div className="space-y-4">
      <p className="text-sm">
        {owner === "organisation"
          ? t(
              `oc8 can then work with this ${name} account for the whole organisation:`,
              `oc8 kann danach für die ganze Organisation mit diesem ${name}-Konto arbeiten:`,
            )
          : t(
              `oc8 can then work with your ${name} account:`,
              `oc8 kann danach mit deinem ${name}-Konto arbeiten:`,
            )}
      </p>
      <ul className="space-y-2 rounded-lg border border-border bg-muted/40 p-3 text-sm">
        {benefits(provider, t).map((line) => (
          <li key={line} className="flex items-start gap-2.5">
            <span className="mt-0.5 grid size-5 shrink-0 place-items-center rounded-full bg-primary/15 text-primary">
              <Check className="size-3" aria-hidden />
            </span>
            <span>{line}</span>
          </li>
        ))}
      </ul>
      {options.length > 0 && (
        <fieldset className="space-y-2">
          <legend className="text-sm font-medium">{t("Optional", "Optional")}</legend>
          {options.map((option) => (
            <label key={option.key} className="flex items-start gap-2.5 text-sm">
              <input
                type="checkbox"
                className="mt-1 size-4"
                checked={isOn(option)}
                onChange={(e) => toggle(option.key, e.target.checked)}
              />
              <span>
                <span className="font-medium">
                  {resolveTranslation(option.label, option.label_translations, lang)}
                </span>
                {option.help && (
                  <span className="block text-xs text-muted-foreground">
                    {resolveTranslation(option.help, option.help_translations, lang)}
                  </span>
                )}
              </span>
            </label>
          ))}
          {preselect && (
            <p className="text-xs text-muted-foreground">
              {t(
                "Signing in with this can fail if your company's Microsoft administrator does not allow it. Then sign in without the tick. Your mails and appointments go on as before.",
                "Die Anmeldung damit kann fehlschlagen, wenn die Microsoft-Administration deiner Firma es nicht erlaubt. Melde dich dann ohne das Häkchen an. Deine Mails und Termine laufen weiter wie bisher.",
              )}
            </p>
          )}
        </fieldset>
      )}
      <p className="text-xs text-muted-foreground">
        {t(
          `Your password stays with ${name}. You can disconnect at any time.`,
          `Dein Passwort bleibt bei ${name}. Du kannst die Verbindung jederzeit trennen.`,
        )}
      </p>
      <button type="button" onClick={signIn} disabled={start.isPending} className={BUTTON}>
        {t(`Sign in with ${name}`, `Mit ${name} anmelden`)}
      </button>
    </div>
  );
}

/** Whether the person's own active sign-in with `provider` already holds
 *  every permission of `option`. */
function heldAlready(option: ScopeOption, mine: Connection[], provider: string): boolean {
  return mine.some((conn) => {
    if (conn.kind !== "oauth" || conn.provider !== provider || conn.owner !== "me") return false;
    if (conn.status !== "active") return false;
    const granted = new Set((conn.scopes ?? []).map((s) => s.toLowerCase()));
    return option.scopes.every((scope) => granted.has(scope.toLowerCase()));
  });
}

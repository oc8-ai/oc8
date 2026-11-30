import { useEffect, useMemo, useState } from "react";
import { ConnectDialog } from "@/components/connections/connect-dialog";
import { type Connection, useMyConnections } from "@/lib/connections";
import {
  type HireConnectionBody,
  type PersonalTemplateDTO,
  type TemplateConnectionDTO,
} from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { usableLogins } from "@/lib/personal-hire";

function toBody(integration: string, login: Connection): HireConnectionBody {
  return login.kind === "oauth"
    ? { integration, oauthConnectionId: login.id }
    : { integration, credentialId: login.id };
}

function LoginChoice({
  conn,
  logins,
  chosen,
  groupName,
  onChoose,
  onConnect,
}: {
  conn: TemplateConnectionDTO;
  logins: Connection[];
  chosen: string | undefined;
  groupName: string;
  onChoose: (id: string) => void;
  onConnect: () => void;
}) {
  const t = useT();
  return (
    <fieldset className="mt-2 space-y-1 pl-6">
      <legend className="sr-only">
        {t(`Your ${conn.label} logins`, `Deine ${conn.label}-Zugänge`)}
      </legend>
      {logins.length === 0 && (
        <p className="text-xs text-muted-foreground">
          {t(
            `You have no ${conn.label} login of your own yet.`,
            `Du hast noch keinen eigenen ${conn.label}-Zugang.`,
          )}
        </p>
      )}
      {logins.map((c) => (
        <label key={c.id} className="flex min-h-9 items-center gap-2 text-sm">
          <input
            type="radio"
            name={groupName}
            checked={chosen === c.id}
            onChange={() => onChoose(c.id)}
          />
          {c.accountLabel || conn.label}
        </label>
      ))}
      <button
        type="button"
        onClick={onConnect}
        aria-label={t(`Connect a new one: ${conn.label}`, `Neuen verbinden: ${conn.label}`)}
        className="text-xs font-medium text-primary hover:underline"
      >
        {t("Connect a new one", "Neuen verbinden")}
      </button>
    </fieldset>
  );
}

/** The member's login choices for a personal template, as the hire wizard
 *  holds them: one of the template's `connectionsAny` (a single available one
 *  needs no choice), any `connectionsOptional` they tick, a login of their own
 *  for each, and their consent to the assistant using their account. */
export interface TemplateLogins {
  template: PersonalTemplateDTO;
  mine: Connection[];
  alt: string | null;
  setPickedAlt: (integration: string) => void;
  loginFor: Record<string, string>;
  setLoginFor: (update: (prev: Record<string, string>) => Record<string, string>) => void;
  optIn: Record<string, boolean>;
  setOptIn: (update: (prev: Record<string, boolean>) => Record<string, boolean>) => void;
  consent: boolean;
  setConsent: (v: boolean) => void;
  connecting: string | null;
  setConnecting: (v: string | null) => void;
  /** Every choice made and consent given: the hire may go. */
  ready: boolean;
  /** The hire body's login part. */
  body: () => { connection?: HireConnectionBody; optionalConnections?: HireConnectionBody[] };
}

export function useTemplateLogins(template: PersonalTemplateDTO): TemplateLogins {
  // Only a template that connects to something needs the member's logins.
  const mineQuery = useMyConnections(
    template.connectionsAny.length > 0 || template.connectionsOptional.length > 0,
  );
  const mine = useMemo(
    () => (Array.isArray(mineQuery.data) ? mineQuery.data : []),
    [mineQuery.data],
  );
  const alternatives = template.connectionsAny;
  const offered = alternatives.filter((a) => a.available);
  const [pickedAlt, setPickedAlt] = useState<string | null>(null);
  const alt = pickedAlt ?? (offered.length === 1 ? offered[0].integration : null);
  const [loginFor, setLoginFor] = useState<Record<string, string>>({});
  const [optIn, setOptIn] = useState<Record<string, boolean>>({});
  const [consent, setConsent] = useState(false);
  const [connecting, setConnecting] = useState<string | null>(null);
  // What the member agreed to is the offer they saw: a new offer (a new
  // token, or another template) starts the choices and the consent over.
  useEffect(() => {
    setPickedAlt(null);
    setLoginFor({});
    setOptIn({});
    setConsent(false);
  }, [template.hireToken]);

  const chosenLogin = (integration: string) =>
    usableLogins(mine, integration).find((c) => c.id === loginFor[integration]);
  const optional = template.connectionsOptional.filter((o) => o.available && optIn[o.integration]);
  const altReady =
    alternatives.length === 0 ||
    (alt !== null &&
      alternatives.some((a) => a.integration === alt && a.available) &&
      !!chosenLogin(alt));
  const optReady = optional.every((o) => !!chosenLogin(o.integration));

  return {
    template,
    mine,
    alt,
    setPickedAlt,
    loginFor,
    setLoginFor,
    optIn,
    setOptIn,
    consent,
    setConsent,
    connecting,
    setConnecting,
    ready: altReady && optReady && consent,
    body: () => {
      const out: { connection?: HireConnectionBody; optionalConnections?: HireConnectionBody[] } =
        {};
      if (alt !== null) {
        const login = chosenLogin(alt);
        if (login) out.connection = toBody(alt, login);
      }
      if (alternatives.length > 0 || optional.length > 0) {
        out.optionalConnections = optional.flatMap((o) => {
          const login = chosenLogin(o.integration);
          return login ? [toBody(o.integration, login)] : [];
        });
      }
      return out;
    },
  };
}

/** The hire wizard's login section for a personal template: which of the
 *  member's own logins the assistant uses, optional ones, and the consent. */
export function TemplateLoginFields({ logins }: { logins: TemplateLogins }) {
  const t = useT();
  const { template, mine, alt, loginFor, optIn, connecting } = logins;
  const alternatives = template.connectionsAny;
  const offered = alternatives.filter((a) => a.available);

  const connectAs = (name: string) => (
    <ConnectDialog
      integration={name}
      open={connecting === name}
      onOpenChange={(o) => logins.setConnecting(o ? name : null)}
      defaultOwner="me"
    />
  );

  return (
    <div className="space-y-4 text-sm">
      {alternatives.length > 0 && (
        <fieldset>
          <legend className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
            {t("Which login should it use?", "Welchen Zugang soll er verwenden?")}
          </legend>
          {alternatives.map((a) => (
            <div key={a.integration}>
              <label className="flex min-h-9 items-center gap-2">
                <input
                  type="radio"
                  name="hire-alternative"
                  disabled={!a.available}
                  checked={alt === a.integration}
                  onChange={() => logins.setPickedAlt(a.integration)}
                />
                {a.label}
                {!a.available && (
                  <span className="text-xs text-muted-foreground">
                    {t("Not available", "Nicht verfügbar")}
                  </span>
                )}
              </label>
              {a.available && alt === a.integration && (
                <LoginChoice
                  conn={a}
                  logins={usableLogins(mine, a.integration)}
                  chosen={loginFor[a.integration]}
                  groupName={`hire-login-${a.integration}`}
                  onChoose={(id) => logins.setLoginFor((p) => ({ ...p, [a.integration]: id }))}
                  onConnect={() => logins.setConnecting(a.integration)}
                />
              )}
            </div>
          ))}
          {offered.length === 0 && (
            <p className="mt-1 text-xs text-muted-foreground">
              {t(
                "None of the logins this assistant needs is available in your organisation.",
                "Keiner der Zugänge, die dieser Assistent braucht, ist in deiner Organisation verfügbar.",
              )}
            </p>
          )}
        </fieldset>
      )}

      {template.connectionsOptional.length > 0 && (
        <fieldset>
          <legend className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
            {t("Optional logins", "Optionale Zugänge")}
          </legend>
          {template.connectionsOptional.map((o) => (
            <div key={o.integration}>
              <label className="flex min-h-9 items-center gap-2">
                <input
                  type="checkbox"
                  disabled={!o.available}
                  checked={!!optIn[o.integration] && o.available}
                  onChange={(e) =>
                    logins.setOptIn((p) => ({ ...p, [o.integration]: e.target.checked }))
                  }
                />
                {o.label}
                {!o.available && (
                  <span className="text-xs text-muted-foreground">
                    {t("Not available", "Nicht verfügbar")}
                  </span>
                )}
              </label>
              {o.available && optIn[o.integration] && (
                <LoginChoice
                  conn={o}
                  logins={usableLogins(mine, o.integration)}
                  chosen={loginFor[o.integration]}
                  groupName={`hire-login-${o.integration}`}
                  onChoose={(id) => logins.setLoginFor((p) => ({ ...p, [o.integration]: id }))}
                  onConnect={() => logins.setConnecting(o.integration)}
                />
              )}
            </div>
          ))}
        </fieldset>
      )}

      <label className="flex items-start gap-2">
        <input
          type="checkbox"
          className="mt-1"
          checked={logins.consent}
          onChange={(e) => logins.setConsent(e.target.checked)}
        />
        {t(
          "Let this assistant use my account. It acts only for me.",
          "Diesen Assistenten mein Konto nutzen lassen. Er handelt nur für mich.",
        )}
      </label>

      {alt !== null && connectAs(alt)}
      {template.connectionsOptional.map((o) =>
        o.integration !== alt ? <div key={o.integration}>{connectAs(o.integration)}</div> : null,
      )}
    </div>
  );
}

import { Check, KeyRound, Mail, Plus, ShieldCheck } from "lucide-react";
import { type ReactNode, useEffect, useMemo, useState } from "react";
import { fill } from "@/components/connections/texts";
import { ConnectDialog } from "@/components/connections/connect-dialog";
import { type Connection, useMyConnections } from "@/lib/connections";
import {
  type HireConnectionBody,
  type PersonalTemplateDTO,
  type TemplateConnectionDTO,
} from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { usableLogins } from "@/lib/personal-hire";
import { cn } from "@/lib/utils";

function toBody(integration: string, login: Connection): HireConnectionBody {
  return login.kind === "oauth"
    ? { integration, oauthConnectionId: login.id }
    : { integration, credentialId: login.id };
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
  /** Whether a service may be chosen: available, or installed and the
   *  hirer may add it to the personal frame. */
  usable: (c: TemplateConnectionDTO) => boolean;
  /** The frame tool keys the chosen services still need in the personal
   *  frame (only ever non-empty for an administrator). */
  frameToolKeys: () => string[];
  /** The hire body's login part. */
  body: () => { connection?: HireConnectionBody; optionalConnections?: HireConnectionBody[] };
}

export function useTemplateLogins(
  template: PersonalTemplateDTO,
  /** An administrator may hire with a service the personal frame does not
   *  hold yet: the wizard adds it to their personal department first. */
  canWidenFrame = false,
): TemplateLogins {
  // Only a template that connects to something needs the member's logins.
  const mineQuery = useMyConnections(
    template.connectionsAny.length > 0 || template.connectionsOptional.length > 0,
  );
  const mine = useMemo(
    () => (Array.isArray(mineQuery.data) ? mineQuery.data : []),
    [mineQuery.data],
  );
  const usable = (c: TemplateConnectionDTO) => c.available || (canWidenFrame && !!c.installed);
  const alternatives = template.connectionsAny;
  const offered = alternatives.filter(usable);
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
  const optional = template.connectionsOptional.filter((o) => usable(o) && optIn[o.integration]);
  const altReady =
    alternatives.length === 0 ||
    (alt !== null &&
      alternatives.some((a) => a.integration === alt && usable(a)) &&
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
    usable,
    frameToolKeys: () =>
      [...alternatives.filter((a) => a.integration === alt), ...optional]
        .filter((c) => !c.available && !!c.toolKey)
        .map((c) => c.toolKey as string),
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

function ServiceIcon({ kind }: { kind: string }) {
  return kind === "oauth" ? <KeyRound className="h-4 w-4" /> : <Mail className="h-4 w-4" />;
}

/** One selectable card: the wizard's own look (trigger options, profile
 *  card), with the native control kept inside for keyboard and screen readers. */
function ChoiceCard({
  type,
  name,
  checked,
  disabled,
  onChange,
  icon,
  title,
  hint,
}: {
  type: "radio" | "checkbox";
  name?: string;
  checked: boolean;
  disabled?: boolean;
  onChange: (checked: boolean) => void;
  icon: ReactNode;
  title: string;
  hint?: string;
}) {
  return (
    <label
      className={cn(
        "flex cursor-pointer items-center gap-3 rounded-xl border p-3 transition",
        checked
          ? "border-primary bg-primary/10 shadow-[0_0_0_1px_var(--primary)]/10"
          : "border-border bg-background/30 hover:border-primary/40",
        disabled && "cursor-not-allowed opacity-50 hover:border-border",
      )}
    >
      <input
        type={type}
        name={name}
        checked={checked}
        disabled={disabled}
        onChange={(e) => onChange(e.target.checked)}
        className="sr-only"
      />
      <span
        className={cn(
          "grid h-9 w-9 shrink-0 place-items-center rounded-lg",
          checked ? "bg-primary/20 text-primary" : "bg-background/60 text-muted-foreground",
        )}
      >
        {icon}
      </span>
      <span className="min-w-0 flex-1">
        <span className="block truncate text-sm font-medium text-foreground">{title}</span>
        {hint && <span className="block truncate text-[11px] text-muted-foreground">{hint}</span>}
      </span>
      <span
        aria-hidden
        className={cn(
          "grid h-5 w-5 shrink-0 place-items-center rounded-full border transition",
          checked ? "border-primary bg-primary text-white" : "border-border",
        )}
      >
        {checked && <Check className="h-3 w-3" />}
      </span>
    </label>
  );
}

function SectionTitle({ children, hint }: { children: ReactNode; hint?: string }) {
  return (
    <div className="mb-2">
      <div className="text-[10px] font-medium uppercase tracking-widest text-muted-foreground">
        {children}
      </div>
      {hint && <p className="mt-0.5 text-[11px] text-muted-foreground">{hint}</p>}
    </div>
  );
}

/** The member's own logins for one service, as cards, and a card to connect
 *  a new one. */
function LoginCards({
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
    <fieldset className="space-y-2">
      <legend className="sr-only">
        {t(`Your ${conn.label} logins`, `Deine ${conn.label}-Zugänge`)}
      </legend>
      {logins.map((c) => (
        <ChoiceCard
          key={c.id}
          type="radio"
          name={groupName}
          checked={chosen === c.id}
          onChange={() => onChoose(c.id)}
          icon={<ServiceIcon kind={conn.kind} />}
          title={c.accountLabel || conn.label}
          hint={fill(t("Your own {service} login", "Dein eigener {service}-Zugang"), {
            service: conn.label,
          })}
        />
      ))}
      {logins.length === 0 && (
        <p className="text-xs text-muted-foreground">
          {t(
            `You have no ${conn.label} login of your own yet.`,
            `Du hast noch keinen eigenen ${conn.label}-Zugang.`,
          )}
        </p>
      )}
      <button
        type="button"
        onClick={onConnect}
        aria-label={t(`Connect a new one: ${conn.label}`, `Neuen verbinden: ${conn.label}`)}
        className="flex w-full items-center gap-3 rounded-xl border border-dashed border-border p-3 text-left text-sm text-muted-foreground transition hover:border-primary/40 hover:text-foreground"
      >
        <span className="grid h-9 w-9 place-items-center rounded-lg bg-background/60">
          <Plus className="h-4 w-4" />
        </span>
        {t("Connect a new one", "Neuen verbinden")}
      </button>
    </fieldset>
  );
}

/** The hire wizard's login section for a personal template: which of the
 *  member's own logins the assistant uses, optional ones, and the consent.
 *  A service the organisation has not installed is not offered at all. */
export function TemplateLoginFields({ logins }: { logins: TemplateLogins }) {
  const t = useT();
  const { template, mine, alt, loginFor, optIn, connecting } = logins;
  const alternatives = template.connectionsAny.filter((a) => a.installed !== false || a.available);
  const optionals = template.connectionsOptional.filter(
    (o) => o.installed !== false || o.available,
  );
  const offered = alternatives.filter(logins.usable);
  const chosenAlt = alternatives.find((a) => a.integration === alt);

  const connectAs = (name: string) => (
    <ConnectDialog
      integration={name}
      open={connecting === name}
      onOpenChange={(o) => logins.setConnecting(o ? name : null)}
      defaultOwner="me"
    />
  );

  return (
    <div className="space-y-5 text-sm">
      {template.connectionsAny.length > 0 && (
        <section>
          <SectionTitle
            hint={t(
              "The assistant reads and acts with this account — only for you.",
              "Der Assistent liest und handelt mit diesem Konto — nur für dich.",
            )}
          >
            {t("Which account should it use?", "Welches Konto soll er nutzen?")}
          </SectionTitle>
          {offered.length === 0 ? (
            <p className="rounded-xl border border-dashed border-border px-3 py-2 text-xs text-muted-foreground">
              {t(
                "None of the logins this assistant needs is available in your organisation.",
                "Keiner der Zugänge, die dieser Assistent braucht, ist in deiner Organisation verfügbar.",
              )}
            </p>
          ) : (
            <div className="space-y-3">
              {alternatives.length > 1 && (
                <div className="grid gap-2 sm:grid-cols-2">
                  {alternatives.map((a) => (
                    <ChoiceCard
                      key={a.integration}
                      type="radio"
                      name="hire-alternative"
                      checked={alt === a.integration}
                      disabled={!logins.usable(a)}
                      onChange={() => logins.setPickedAlt(a.integration)}
                      icon={<ServiceIcon kind={a.kind} />}
                      title={a.label}
                      hint={logins.usable(a) ? undefined : t("Not available", "Nicht verfügbar")}
                    />
                  ))}
                </div>
              )}
              {chosenAlt && logins.usable(chosenAlt) && (
                <LoginCards
                  conn={chosenAlt}
                  logins={usableLogins(mine, chosenAlt.integration)}
                  chosen={loginFor[chosenAlt.integration]}
                  groupName={`hire-login-${chosenAlt.integration}`}
                  onChoose={(id) =>
                    logins.setLoginFor((p) => ({ ...p, [chosenAlt.integration]: id }))
                  }
                  onConnect={() => logins.setConnecting(chosenAlt.integration)}
                />
              )}
            </div>
          )}
        </section>
      )}

      {optionals.length > 0 && (
        <section>
          <SectionTitle>{t("Optional logins", "Optionale Zugänge")}</SectionTitle>
          <div className="space-y-2">
            {optionals.map((o) => (
              <div key={o.integration} className="space-y-2">
                <ChoiceCard
                  type="checkbox"
                  checked={!!optIn[o.integration] && logins.usable(o)}
                  disabled={!logins.usable(o)}
                  onChange={(on) => logins.setOptIn((p) => ({ ...p, [o.integration]: on }))}
                  icon={<ServiceIcon kind={o.kind} />}
                  title={o.label}
                  hint={logins.usable(o) ? undefined : t("Not available", "Nicht verfügbar")}
                />
                {logins.usable(o) && optIn[o.integration] && (
                  <div className="pl-4">
                    <LoginCards
                      conn={o}
                      logins={usableLogins(mine, o.integration)}
                      chosen={loginFor[o.integration]}
                      groupName={`hire-login-${o.integration}`}
                      onChoose={(id) => logins.setLoginFor((p) => ({ ...p, [o.integration]: id }))}
                      onConnect={() => logins.setConnecting(o.integration)}
                    />
                  </div>
                )}
              </div>
            ))}
          </div>
        </section>
      )}

      <section>
        <SectionTitle>{t("Your consent", "Deine Zustimmung")}</SectionTitle>
        <ChoiceCard
          type="checkbox"
          checked={logins.consent}
          onChange={(on) => logins.setConsent(on)}
          icon={<ShieldCheck className="h-4 w-4" />}
          title={t(
            "Let this assistant use my account. It acts only for me.",
            "Diesen Assistenten mein Konto nutzen lassen. Er handelt nur für mich.",
          )}
          hint={t(
            "You can take this back any time on the assistant's page.",
            "Du kannst das jederzeit auf der Seite des Assistenten zurücknehmen.",
          )}
        />
      </section>

      {alt !== null && connectAs(alt)}
      {optionals.map((o) =>
        o.integration !== alt ? <div key={o.integration}>{connectAs(o.integration)}</div> : null,
      )}
    </div>
  );
}

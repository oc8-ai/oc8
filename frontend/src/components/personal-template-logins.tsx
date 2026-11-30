import { Check, KeyRound, Mail } from "lucide-react";
import { type ReactNode, useEffect, useState } from "react";
import { LoginSelect } from "@/components/login-select";
import {
  type HireConnectionBody,
  type PersonalTemplateDTO,
  type TemplateConnectionDTO,
} from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

function toBody(conn: TemplateConnectionDTO, loginId: string): HireConnectionBody {
  return conn.kind === "oauth"
    ? { integration: conn.integration, oauthConnectionId: loginId }
    : { integration: conn.integration, credentialId: loginId };
}

/** The login choices for a personal template, as the hire wizard holds them:
 *  one of the template's `connectionsAny` (a single usable one needs no
 *  choice), any `connectionsOptional` ticked, and a login for each -- the
 *  person's own or an organisation login enabled for their personal
 *  department. Choosing the login is the consent; there is no extra tick. */
export interface TemplateLogins {
  template: PersonalTemplateDTO;
  alt: string | null;
  setPickedAlt: (integration: string) => void;
  loginFor: Record<string, string>;
  setLoginFor: (update: (prev: Record<string, string>) => Record<string, string>) => void;
  optIn: Record<string, boolean>;
  setOptIn: (update: (prev: Record<string, boolean>) => Record<string, boolean>) => void;
  /** Every choice made: the hire may go. */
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
  const usable = (c: TemplateConnectionDTO) => c.available || (canWidenFrame && !!c.installed);
  const alternatives = template.connectionsAny;
  const offered = alternatives.filter(usable);
  const [pickedAlt, setPickedAlt] = useState<string | null>(null);
  const alt = pickedAlt ?? (offered.length === 1 ? offered[0].integration : null);
  const [loginFor, setLoginFor] = useState<Record<string, string>>({});
  const [optIn, setOptIn] = useState<Record<string, boolean>>({});
  useEffect(() => {
    setPickedAlt(null);
    setLoginFor({});
    setOptIn({});
  }, [template.hireToken]);

  const altConn = alternatives.find((a) => a.integration === alt && usable(a));
  const optional = template.connectionsOptional.filter((o) => usable(o) && optIn[o.integration]);
  const altReady = alternatives.length === 0 || (!!altConn && !!loginFor[altConn.integration]);
  const optReady = optional.every((o) => !!loginFor[o.integration]);

  return {
    template,
    alt,
    setPickedAlt,
    loginFor,
    setLoginFor,
    optIn,
    setOptIn,
    ready: altReady && optReady,
    usable,
    frameToolKeys: () =>
      [...(altConn ? [altConn] : []), ...optional]
        .filter((c) => !c.available && !!c.toolKey)
        .map((c) => c.toolKey as string),
    body: () => {
      const out: { connection?: HireConnectionBody; optionalConnections?: HireConnectionBody[] } =
        {};
      if (altConn && loginFor[altConn.integration]) {
        out.connection = toBody(altConn, loginFor[altConn.integration]);
      }
      if (alternatives.length > 0 || optional.length > 0) {
        out.optionalConnections = optional.flatMap((o) =>
          loginFor[o.integration] ? [toBody(o, loginFor[o.integration])] : [],
        );
      }
      return out;
    },
  };
}

function ServiceIcon({ kind }: { kind: string }) {
  return kind === "oauth" ? <KeyRound className="h-4 w-4" /> : <Mail className="h-4 w-4" />;
}

/** One service as a tile: tick it to use it; once ticked it holds the
 *  dropdown of logins. The wizard's own look (profile card, trigger tiles). */
function ServiceTile({
  type,
  name,
  conn,
  checked,
  disabled,
  onCheck,
  children,
}: {
  type: "radio" | "checkbox";
  name?: string;
  conn: TemplateConnectionDTO;
  checked: boolean;
  disabled?: boolean;
  onCheck: (checked: boolean) => void;
  children?: ReactNode;
}) {
  const t = useT();
  return (
    <div
      className={cn(
        "rounded-xl border-2 p-3 transition",
        checked
          ? "border-primary bg-primary/5"
          : "border-border bg-background/30 hover:border-primary/40",
        disabled && "opacity-50 hover:border-border",
      )}
    >
      <label
        className={cn(
          "flex items-center gap-3",
          disabled ? "cursor-not-allowed" : "cursor-pointer",
        )}
      >
        <input
          type={type}
          name={name}
          checked={checked}
          disabled={disabled}
          onChange={(e) => onCheck(e.target.checked)}
          className="sr-only"
        />
        <span
          className={cn(
            "grid h-9 w-9 shrink-0 place-items-center rounded-lg",
            checked ? "bg-primary/15 text-primary" : "bg-background/60 text-muted-foreground",
          )}
        >
          <ServiceIcon kind={conn.kind} />
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-medium text-foreground">{conn.label}</span>
          {disabled && (
            <span className="block truncate text-[11px] text-muted-foreground">
              {t("Not available", "Nicht verfügbar")}
            </span>
          )}
        </span>
        <span
          aria-hidden
          className={cn(
            "grid h-5 w-5 shrink-0 place-items-center border transition",
            type === "radio" ? "rounded-full" : "rounded-md",
            checked ? "border-primary bg-primary text-white" : "border-border",
          )}
        >
          {checked && <Check className="h-3 w-3" />}
        </span>
      </label>
      {checked && children && <div className="mt-3">{children}</div>}
    </div>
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

/** The hire wizard's login section for a personal template: a tile per
 *  service the organisation has installed, each with its logins. */
export function TemplateLoginFields({
  logins,
  departmentId,
}: {
  logins: TemplateLogins;
  departmentId: string;
}) {
  const t = useT();
  const { template, alt, loginFor, optIn } = logins;
  const installed = (c: TemplateConnectionDTO) => c.installed !== false || c.available;
  const alternatives = template.connectionsAny.filter(installed);
  const optionals = template.connectionsOptional.filter(installed);
  const offered = alternatives.filter(logins.usable);

  const loginSelect = (conn: TemplateConnectionDTO) => (
    <LoginSelect
      service={conn}
      departmentId={departmentId}
      personal
      value={loginFor[conn.integration] ?? ""}
      onChange={(id) => logins.setLoginFor((p) => ({ ...p, [conn.integration]: id }))}
      ariaLabel={t(`Login for ${conn.label}`, `Zugang für ${conn.label}`)}
    />
  );

  return (
    <div className="space-y-5 text-sm">
      {template.connectionsAny.length > 0 && (
        <section>
          <SectionTitle
            hint={t(
              "The assistant reads and acts with this login.",
              "Der Assistent liest und handelt mit diesem Zugang.",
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
            <div className="grid gap-2.5 sm:grid-cols-2">
              {alternatives.map((a) => (
                <ServiceTile
                  key={a.integration}
                  type="radio"
                  name="hire-alternative"
                  conn={a}
                  checked={alt === a.integration && logins.usable(a)}
                  disabled={!logins.usable(a)}
                  onCheck={() => logins.setPickedAlt(a.integration)}
                >
                  {loginSelect(a)}
                </ServiceTile>
              ))}
            </div>
          )}
        </section>
      )}

      {optionals.length > 0 && (
        <section>
          <SectionTitle>{t("Optional logins", "Optionale Zugänge")}</SectionTitle>
          <div className="grid gap-2.5 sm:grid-cols-2">
            {optionals.map((o) => (
              <ServiceTile
                key={o.integration}
                type="checkbox"
                conn={o}
                checked={!!optIn[o.integration] && logins.usable(o)}
                disabled={!logins.usable(o)}
                onCheck={(on) => logins.setOptIn((p) => ({ ...p, [o.integration]: on }))}
              >
                {loginSelect(o)}
              </ServiceTile>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}

import { Check, KeyRound, Mail } from "lucide-react";
import { type ReactNode, useEffect, useState } from "react";
import { LoginSelect } from "@/components/login-select";
import { type HireConnectionBody, type TemplateConnectionDTO } from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

function toBody(conn: TemplateConnectionDTO, loginId: string): HireConnectionBody {
  return conn.kind === "oauth"
    ? { integration: conn.integration, oauthConnectionId: loginId }
    : { integration: conn.integration, credentialId: loginId };
}

/** What the login choices are made for: a personal template (its hire token
 *  pins the offer) or a department template that connects to capas. */
export interface TemplateLoginSource {
  capaId: string;
  hireToken?: string;
  connectionsAny: TemplateConnectionDTO[];
  connectionsOptional: TemplateConnectionDTO[];
  /** More than one of `connectionsAny` may be chosen. */
  connectionsSeveral?: boolean;
}

/** The login choices for a template, as the hire wizard holds them: one of
 *  the template's `connectionsAny` (a single usable one needs no choice) --
 *  or several of them when the template allows it --, any
 *  `connectionsOptional` ticked, and a login for each: the person's own or
 *  an organisation login enabled for the department. Choosing the login is
 *  the consent; there is no extra tick. */
export interface TemplateLogins {
  template: TemplateLoginSource;
  /** The chosen one of `connectionsAny`; with several, the first of them. */
  alt: string | null;
  setPickedAlt: (integration: string) => void;
  /** With `connectionsSeveral`: tick or untick one of `connectionsAny`. */
  setAltOn: (integration: string, on: boolean) => void;
  /** Every service the agent is bound to with these choices. */
  chosen: string[];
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
  template: TemplateLoginSource,
  /** An administrator may hire with a service the personal frame does not
   *  hold yet: the wizard adds it to their personal department first. */
  canWidenFrame = false,
): TemplateLogins {
  const usable = (c: TemplateConnectionDTO) => c.available || (canWidenFrame && !!c.installed);
  const alternatives = template.connectionsAny;
  const several = !!template.connectionsSeveral;
  const offered = alternatives.filter(usable);
  const [pickedAlt, setPickedAlt] = useState<string | null>(null);
  const [altOn, setAltOn] = useState<Record<string, boolean>>({});
  const [loginFor, setLoginFor] = useState<Record<string, string>>({});
  const [optIn, setOptIn] = useState<Record<string, boolean>>({});
  useEffect(() => {
    setPickedAlt(null);
    setAltOn({});
    setLoginFor({});
    setOptIn({});
  }, [template.capaId, template.hireToken]);

  // A single usable alternative needs no choice, with or without `several`.
  const alts = several
    ? offered.filter((a) => offered.length === 1 || altOn[a.integration])
    : offered.filter(
        (a) => a.integration === (pickedAlt ?? (offered.length === 1 ? a.integration : null)),
      );
  const optional = template.connectionsOptional.filter((o) => usable(o) && optIn[o.integration]);
  const bound = [...alts, ...optional];
  const altReady = alternatives.length === 0 || alts.length > 0;

  return {
    template,
    alt: alts[0]?.integration ?? null,
    setPickedAlt,
    setAltOn: (integration, on) => setAltOn((prev) => ({ ...prev, [integration]: on })),
    chosen: bound.map((c) => c.integration),
    loginFor,
    setLoginFor,
    optIn,
    setOptIn,
    ready: altReady && bound.every((c) => !!loginFor[c.integration]),
    usable,
    frameToolKeys: () => bound.filter((c) => !c.available && !!c.toolKey).map((c) => c.toolKey!),
    body: () => {
      const out: { connection?: HireConnectionBody; optionalConnections?: HireConnectionBody[] } =
        {};
      const [first, ...further] = alts.filter((a) => !!loginFor[a.integration]);
      if (first) out.connection = toBody(first, loginFor[first.integration]);
      if (alternatives.length > 0 || optional.length > 0) {
        // Further alternatives travel with the optional ones.
        out.optionalConnections = [...further, ...optional].flatMap((o) =>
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

/** The hire wizard's login section for a template: a tile per service the
 *  organisation has installed, each with its logins. `organisationOnly`: a
 *  department template, which is bound to organisation logins alone. */
export function TemplateLoginFields({
  logins,
  departmentId,
  organisationOnly = false,
}: {
  logins: TemplateLogins;
  departmentId: string;
  organisationOnly?: boolean;
}) {
  const t = useT();
  const { template, loginFor, optIn } = logins;
  const several = !!template.connectionsSeveral;
  const installed = (c: TemplateConnectionDTO) => c.installed !== false || c.available;
  const alternatives = template.connectionsAny.filter(installed);
  const optionals = template.connectionsOptional.filter(installed);
  const offered = alternatives.filter(logins.usable);

  const loginSelect = (conn: TemplateConnectionDTO) => (
    <LoginSelect
      service={conn}
      departmentId={departmentId}
      // Always: a template or copy hire binds only organisation logins
      // enabled for the department, an administrator's too
      // (`resolve_department_bindings`). A login connected here is enabled
      // for it on creation (`LoginSelect`).
      personal
      organisationOnly={organisationOnly}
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
            hint={
              several
                ? t(
                    "Choose one or more. The agent reads and acts with these logins.",
                    "Wähle einen oder mehrere. Der Agent liest und handelt mit diesen Zugängen.",
                  )
                : t(
                    "The assistant reads and acts with this login.",
                    "Der Assistent liest und handelt mit diesem Zugang.",
                  )
            }
          >
            {several
              ? t("Which accounts should it use?", "Welche Konten soll er nutzen?")
              : t("Which account should it use?", "Welches Konto soll er nutzen?")}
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
                  type={several ? "checkbox" : "radio"}
                  name={several ? undefined : "hire-alternative"}
                  conn={a}
                  checked={logins.chosen.includes(a.integration) && logins.usable(a)}
                  disabled={!logins.usable(a)}
                  onCheck={(on) =>
                    several
                      ? logins.setAltOn(a.integration, on)
                      : logins.setPickedAlt(a.integration)
                  }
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

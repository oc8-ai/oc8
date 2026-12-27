// What the sections of a thing's page are made of.
import type { ReactNode } from "react";
import { Link } from "@tanstack/react-router";
import { ExternalLink } from "lucide-react";

import { Panel } from "@/components/app-shell";
import { fill } from "@/components/connections/texts";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import type { WorldCard } from "@/lib/world-map-api";
import { isWebAddress } from "@/lib/web-address";
import { formatDay } from "./world-texts";

export const BUTTON =
  "rounded-md border border-border bg-panel px-2.5 py-1 text-xs font-medium text-muted-foreground transition hover:text-foreground disabled:opacity-50 aria-disabled:opacity-50";

export function Section({
  title,
  icon,
  children,
}: {
  title: string;
  /** Says nothing the title does not: hidden from screen readers. */
  icon?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section aria-label={title}>
      <Panel className="space-y-3 p-4">
        <h3 className="flex items-center gap-1.5 text-sm font-semibold">
          {icon}
          {title}
        </h3>
        {children}
      </Panel>
    </section>
  );
}

export function Note({ children }: { children: ReactNode }) {
  return <p className="text-xs text-muted-foreground">{children}</p>;
}

/** The way to the record in its system, or what to look for there. `exact`: the
 *  system alone would not say which of several records it is. */
export function SystemLink({
  card,
  exact = false,
}: {
  card: Pick<WorldCard, "system" | "record" | "url">;
  exact?: boolean;
}) {
  const t = useT();
  // The address comes from a system: nothing but a web address is followed.
  if (!isWebAddress(card.url)) {
    return (
      <span className="text-xs text-muted-foreground [overflow-wrap:anywhere]">
        {card.system} {card.record}
      </span>
    );
  }
  const place = exact ? `${card.system} ${card.record}` : card.system;
  return (
    <a
      href={card.url}
      target="_blank"
      rel="noopener noreferrer"
      aria-label={fill(t("Open in {system} (new tab)", "In {system} öffnen (neuer Tab)"), {
        system: place,
      })}
      className="inline-flex min-w-0 items-center gap-1 text-xs text-muted-foreground underline-offset-2 transition [overflow-wrap:anywhere] hover:text-foreground hover:underline"
    >
      {place}
      <ExternalLink className="size-3 shrink-0" aria-hidden />
    </a>
  );
}

/** How a record stands, in words. */
export function useStanding() {
  const t = useT();
  const { lang } = useLang();
  return (card: WorldCard): string[] => {
    const about: string[] = [];
    if (card.statusLabel) {
      about.push(resolveTranslation(card.statusLabel, card.statusLabelTranslations, lang));
    }
    // Once it is closed, the day says nothing any more.
    if (card.dueOn && card.isOpen !== false) {
      about.push(`${t("Due", "Fällig")} ${formatDay(card.dueOn, lang)}`);
    }
    if (card.archived) about.push(t("Archived", "Archiviert"));
    return about;
  };
}

/** A record that leads to its own page, and beside it the way into its system. */
export function CardRow({ card, kind }: { card: WorldCard; kind?: string }) {
  const standing = useStanding();
  const about = [...(kind ? [kind] : []), ...standing(card)];
  return (
    <li className="flex items-baseline justify-between gap-3 py-2 first:pt-0 last:pb-0">
      <Link
        to="/overview/$refId"
        params={{ refId: card.refId }}
        className="min-w-0 flex-1 transition hover:text-primary"
      >
        <span className="block text-sm [overflow-wrap:anywhere]">{card.name}</span>
        {about.length > 0 && (
          <span className="block text-xs text-muted-foreground [overflow-wrap:anywhere]">
            {about.join(" · ")}
          </span>
        )}
      </Link>
      <span className="max-w-[45%] shrink-0">
        <SystemLink card={card} />
      </span>
    </li>
  );
}

export const LIST = "divide-y divide-border/60";

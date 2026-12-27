// A row of a person's own appointments and mails, wherever they are listed.
import type { Ref } from "react";
import { Link } from "@tanstack/react-router";
import { CalendarDays, ExternalLink, Mail } from "lucide-react";

import { useLang, useT } from "@/lib/i18n";
import { isWebAddress } from "@/lib/web-address";
import type { OwnEntry } from "@/lib/world-own-api";
import { peopleText, whenText } from "./own-texts";
import { LIST } from "./thing-parts";

export function OwnRows({
  entries,
  list,
  under = null,
  withThings = false,
}: {
  entries: OwnEntry[];
  list?: Ref<HTMLUListElement>;
  /** The day these stand under. */
  under?: string | null;
  /** Leads to the records of the overview they have to do with. */
  withThings?: boolean;
}) {
  return (
    <ul ref={list} className={LIST}>
      {entries.map((one) => (
        <OwnRow key={one.id} entry={one} under={under} withThings={withThings} />
      ))}
    </ul>
  );
}

function OwnRow({
  entry,
  under,
  withThings,
}: {
  entry: OwnEntry;
  under: string | null;
  withThings: boolean;
}) {
  const t = useT();
  const { lang } = useLang();
  const isMail = entry.kind === "mail";
  const Icon = isMail ? Mail : CalendarDays;
  const title =
    entry.title.trim() ||
    (isMail ? t("(No subject)", "(Ohne Betreff)") : t("(No title)", "(Ohne Titel)"));
  // Of the address of an online meeting its name is enough.
  const place = isWebAddress(entry.place) ? new URL(entry.place).host : entry.place;
  const about = [whenText(entry, under, t, lang), place, peopleText(entry, t)];
  const things = withThings ? entry.things : [];
  return (
    <li className="flex gap-3 py-2 first:pt-0 last:pb-0">
      <Icon className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden />
      <div className="min-w-0 flex-1 space-y-0.5">
        {/* The address comes from a system: nothing but a web address is followed. */}
        {isWebAddress(entry.url) ? (
          <a
            href={entry.url}
            target="_blank"
            rel="noopener noreferrer"
            className="block text-sm transition [overflow-wrap:anywhere] hover:text-primary"
          >
            {title}
            <ExternalLink
              className="ml-1 inline size-3 align-baseline text-muted-foreground"
              aria-hidden
            />
            <span className="sr-only"> {t("(new tab)", "(neuer Tab)")}</span>
          </a>
        ) : (
          <p className="text-sm [overflow-wrap:anywhere]">{title}</p>
        )}
        <p className="text-xs text-muted-foreground [overflow-wrap:anywhere]">
          {about.filter(Boolean).join(" · ")}
        </p>
        {things.length > 0 && (
          <p className="flex flex-wrap gap-x-3 gap-y-1 text-xs">
            {things.map((one) => (
              <Link
                key={one.refId}
                to="/overview/$refId"
                params={{ refId: one.refId }}
                className="text-muted-foreground underline underline-offset-2 transition [overflow-wrap:anywhere] hover:text-foreground"
              >
                {one.name}
              </Link>
            ))}
          </p>
        )}
      </div>
    </li>
  );
}

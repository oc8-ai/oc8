// A row of a person's own appointments, mails and chats, wherever they are listed.
import { Fragment, useId, type ReactNode, type Ref } from "react";
import { Link } from "@tanstack/react-router";
import { CalendarDays, Circle, ExternalLink, Mail, MessagesSquare } from "lucide-react";

import { useLang, useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { isWebAddress } from "@/lib/web-address";
import type { OwnEntry, OwnPerson } from "@/lib/world-own-api";
import { MailAddress, Outside } from "./own-outside";
import { isVisible, peopleOf, roleOf, shortMail, whenText } from "./own-texts";
import { BUTTON, LIST } from "./thing-parts";

export function OwnRows({
  entries,
  list,
  under = null,
  withThings = false,
  onShare,
}: {
  entries: OwnEntry[];
  list?: Ref<HTMLUListElement>;
  /** The day these stand under. */
  under?: string | null;
  /** Leads to the records of the overview they have to do with. */
  withThings?: boolean;
  /** Opens the dialog to share a sentence. Without it there is nothing to share to. */
  onShare?: (entry: OwnEntry, button: HTMLElement) => void;
}) {
  return (
    <ul ref={list} className={LIST}>
      {entries.map((one) => (
        <OwnRow key={one.id} entry={one} under={under} withThings={withThings} onShare={onShare} />
      ))}
    </ul>
  );
}

type T = (en: string, de: string) => string;

/** How a kind looks, what it is called, and what stands where it has no title. */
function lookOf(kind: OwnEntry["kind"], t: T) {
  switch (kind) {
    case "appointment":
      return {
        Icon: CalendarDays,
        name: t("Appointment", "Termin"),
        untitled: t("(No title)", "(Ohne Titel)"),
      };
    case "mail":
      return {
        Icon: Mail,
        name: t("Mail", "Mail"),
        untitled: t("(No subject)", "(Ohne Betreff)"),
      };
    case "chat":
      return {
        Icon: MessagesSquare,
        name: t("Chat", "Chat"),
        untitled: t("Chat without a topic", "Chat ohne Thema"),
      };
    default:
      // One that only a newer server knows.
      kind satisfies never;
      return { Icon: Circle, name: null, untitled: t("(No title)", "(Ohne Titel)") };
  }
}

function OwnRow({
  entry,
  under,
  withThings,
  onShare,
}: {
  entry: OwnEntry;
  under: string | null;
  withThings: boolean;
  onShare?: (entry: OwnEntry, button: HTMLElement) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const id = useId();
  const { Icon, name, untitled } = lookOf(entry.kind, t);
  const hasPeople = peopleOf(entry).length > 0;
  // A chat without a topic goes by who is in it.
  const byPeople = entry.kind === "chat" && !isVisible(entry.title) && hasPeople;
  const title = isVisible(entry.title) ? (
    <Outside>{entry.title.trim()}</Outside>
  ) : byPeople ? (
    <Names people={peopleOf(entry)} plain />
  ) : (
    untitled
  );
  // Of the address of an online meeting its name is enough.
  const place = isWebAddress(entry.place) ? new URL(entry.place).host : entry.place;
  const about: ReactNode[] = [whenText(entry, under, t, lang)];
  if (isVisible(place)) about.push(<Outside>{place}</Outside>);
  if (hasPeople && !byPeople) about.push(<People entry={entry} />);
  const things = withThings ? entry.things : [];
  return (
    <li className="relative flex gap-3 py-2 first:pt-0 last:pb-0">
      <Icon className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden />
      {name && <span className="sr-only">{name}</span>}
      <div className="min-w-0 flex-1 space-y-0.5">
        {/* The address comes from a system: nothing but a web address is followed. */}
        {isWebAddress(entry.url) ? (
          <a
            href={entry.url}
            target="_blank"
            rel="noopener noreferrer"
            className="block text-sm transition [overflow-wrap:anywhere] hover:text-primary"
          >
            <span id={id}>{title}</span>
            <ExternalLink
              className="ml-1 inline size-3 align-baseline text-muted-foreground"
              aria-hidden
            />
            <span className="sr-only"> {t("(new tab)", "(neuer Tab)")}</span>
          </a>
        ) : (
          <p id={id} className="text-sm [overflow-wrap:anywhere]">
            {title}
          </p>
        )}
        <p className="text-xs text-muted-foreground [overflow-wrap:anywhere]">
          {about.map((one, n) => (
            <Fragment key={n}>
              {n > 0 && " · "}
              {one}
            </Fragment>
          ))}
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
                <Outside>{one.name}</Outside>
              </Link>
            ))}
          </p>
        )}
      </div>
      {/* Not of a kind that only a newer server knows. */}
      {onShare && name && (
        <button
          type="button"
          aria-describedby={id}
          onClick={(event) => onShare(entry, event.currentTarget)}
          className={cn(BUTTON, "shrink-0 self-start")}
        >
          {t("Share", "Teilen")}
        </button>
      )}
    </li>
  );
}

const FEW_PEOPLE = 3;

function People({ entry }: { entry: OwnEntry }) {
  const t = useT();
  const role = roleOf(entry);
  const text =
    role === "with"
      ? t("With {people}", "Mit {people}")
      : role === "to"
        ? t("To {people}", "An {people}")
        : t("From {people}", "Von {people}");
  const [before, after] = text.split("{people}");
  return (
    <>
      {before}
      <Names people={peopleOf(entry)} />
      {after}
    </>
  );
}

/** The first few, and how many more there are. `plain`: within a link, where nothing else
 *  can be pressed. */
function Names({ people, plain = false }: { people: OwnPerson[]; plain?: boolean }) {
  const more = people.length - FEW_PEOPLE;
  return (
    <>
      {people.slice(0, FEW_PEOPLE).map((one, n) => (
        <Fragment key={n}>
          {n > 0 && ", "}
          {plain ? (
            <Outside>{one.name ?? shortMail(one.mail ?? "")}</Outside>
          ) : (
            <Person person={one} />
          )}
        </Fragment>
      ))}
      {more > 0 && ` +${more}`}
    </>
  );
}

/** Who sends a mail chooses the name, so the address stands beside it. */
function Person({ person: { name, mail, role } }: { person: OwnPerson }) {
  const t = useT();
  if (!name || name.toLowerCase() === mail?.toLowerCase()) {
    return mail && <MailAddress>{mail}</MailAddress>;
  }
  return (
    <>
      <Outside>{name}</Outside>
      {role === "from" && (
        <>
          {" ("}
          {mail ? <MailAddress>{mail}</MailAddress> : t("address unknown", "Adresse unbekannt")})
        </>
      )}
    </>
  );
}

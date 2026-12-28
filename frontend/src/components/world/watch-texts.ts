// What can be watched the server says (`WatchChoices`); here are the words for it: "tell me when an invoice is paid".
import { fill } from "@/components/connections/texts";
import type { WorldCard, WorldThing } from "@/lib/world-map-api";
import type { WatchChoices, WatchEvent, WatchLink, WorldWatch } from "@/lib/world-watch-api";
import { inOrder, kindName, kindsLabel } from "./world-texts";

type T = (en: string, de: string) => string;

export type WatchTarget =
  | { on: "thing"; thing: WorldThing; refId: string }
  | { on: "list"; listKind: string; openOnly: boolean };

export interface EventGroup {
  kind: string;
  /** Of the entry itself, not of what is linked to it. */
  own: boolean;
  events: WatchEvent[];
}

/** The kind of the entry itself; a list has none. */
export const ownKindOf = (target: WatchTarget) =>
  target.on === "thing" &&
  (target.thing.records.find((one) => one.refId === target.refId)?.kind ?? target.thing.kind);

/** What there is to choose, by kind: at a thing itself first, then at what is linked. */
export function eventGroups(target: WatchTarget, { events }: WatchChoices): EventGroup[] {
  const own = ownKindOf(target);
  const kinds = inOrder(events.map((one) => one.kind));
  return [...kinds.filter((kind) => kind === own), ...kinds.filter((kind) => kind !== own)].map(
    (kind) => ({
      kind,
      own: kind === own,
      events: events
        .filter((one) => one.kind === kind)
        .flatMap(({ what }) => what.map((one) => ({ kind, what: one }))),
    }),
  );
}

/** A kind that a system brought along, in its own word: "delivery_van". */
function ownWord(kind: string, t: T): string | null {
  if (kindName(kind, t) !== kindName("", t)) return null;
  const word = kind.replaceAll("_", " ");
  return word.charAt(0).toUpperCase() + word.slice(1);
}
/** Not "other records": two of these have to be told apart. */
export const watchedKind = (kind: string, t: T) => ownWord(kind, t) ?? kindName(kind, t);
export const watchedKinds = (kind: string, t: T) => ownWord(kind, t) ?? kindsLabel(kind, t);

/** After "when". `own`: it happens to the entry itself. */
export function watchEventText({ kind, what }: WatchEvent, own: boolean, t: T): string {
  if (own) {
    switch (what) {
      case "status_changed":
        return t("the status changes", "sich der Status ändert");
      case "confirmed":
        return t("it is confirmed", "das bestätigt wird");
      case "paid":
        return t("it is paid", "das bezahlt wird");
      case "done":
        return t("it is completed", "das abgeschlossen wird");
      case "cancelled":
        return t("it is cancelled", "das storniert wird");
      case "won":
        return t("it is won", "das gewonnen wird");
      case "closed":
        return t("it is closed", "das geschlossen wird");
      default:
        return t("something about it changes", "sich daran etwas ändert");
    }
  }
  switch (`${kind}.${what}`) {
    case "company.created":
      return t("a new company is added", "ein neues Unternehmen dazukommt");
    case "person.created":
      return t("a new person is added", "eine neue Person dazukommt");
    case "project.created":
      return t("a new project is added", "ein neues Projekt dazukommt");
    case "deal.created":
      return t("a new sales opportunity is added", "eine neue Verkaufschance dazukommt");
    case "deal.status_changed":
      return t(
        "the status of a sales opportunity changes",
        "sich der Status einer Verkaufschance ändert",
      );
    case "ticket.created":
      return t("a new support ticket is added", "ein neues Support-Ticket dazukommt");
    case "ticket.status_changed":
      return t(
        "the status of a support ticket changes",
        "sich der Status eines Support-Tickets ändert",
      );
    case "order.created":
      return t("a new order is added", "ein neuer Auftrag dazukommt");
    case "order.confirmed":
      return t("an order is confirmed", "ein Auftrag bestätigt wird");
    case "order.cancelled":
      return t("an order is cancelled", "ein Auftrag storniert wird");
    case "invoice.created":
      return t("a new invoice is added", "eine neue Rechnung dazukommt");
    case "invoice.confirmed":
      return t("an invoice is confirmed", "eine Rechnung bestätigt wird");
    case "invoice.paid":
      return t("an invoice is paid", "eine Rechnung bezahlt wird");
    case "invoice.cancelled":
      return t("an invoice is cancelled", "eine Rechnung storniert wird");
    case "credit_note.created":
      return t("a new credit note is added", "eine neue Gutschrift dazukommt");
    case "credit_note.confirmed":
      return t("a credit note is confirmed", "eine Gutschrift bestätigt wird");
    case "credit_note.paid":
      return t("a credit note is paid", "eine Gutschrift bezahlt wird");
    case "credit_note.cancelled":
      return t("a credit note is cancelled", "eine Gutschrift storniert wird");
    case "address.created":
      return t("a new address is added", "eine neue Adresse dazukommt");
    case "task.created":
      return t("a new task is added", "eine neue Aufgabe dazukommt");
    case "task.status_changed":
      return t("the status of a task changes", "sich der Status einer Aufgabe ändert");
    case "task.done":
      return t("a task is completed", "eine Aufgabe abgeschlossen wird");
    case "task.cancelled":
      return t("a task is cancelled", "eine Aufgabe abgebrochen wird");
    case "appointment.created":
      return t("a new appointment is added", "ein neuer Termin dazukommt");
    case "document.created":
      return t("a new document is added", "ein neues Dokument dazukommt");
    case "product.created":
      return t("a new product is added", "ein neues Produkt dazukommt");
    default:
      // A kind or an event of it that this app has no words for.
      return fill(happensText(what, t), { kind: watchedKind(kind, t) });
  }
}

function happensText(what: string, t: T): string {
  switch (what) {
    case "created":
      return t("something new is added: {kind}", "etwas Neues dazukommt: {kind}");
    case "status_changed":
      return t("a status changes: {kind}", "sich ein Status ändert: {kind}");
    case "confirmed":
      return t("something is confirmed: {kind}", "etwas bestätigt wird: {kind}");
    case "won":
      return t("something is won: {kind}", "etwas gewonnen wird: {kind}");
    case "paid":
      return t("something is paid: {kind}", "etwas bezahlt wird: {kind}");
    case "done":
      return t("something is completed: {kind}", "etwas abgeschlossen wird: {kind}");
    case "cancelled":
      return t("something is cancelled: {kind}", "etwas storniert wird: {kind}");
    case "closed":
      return t("something is closed: {kind}", "etwas geschlossen wird: {kind}");
    default:
      return t("something changes: {kind}", "sich etwas ändert: {kind}");
  }
}

/** Also of one that there is not yet. */
export interface Watched {
  on: { kind: WorldWatch["on"]["kind"]; record: Pick<WorldCard, "kind"> | null };
  events: WatchEvent[];
}

/** All of what a watch tells of, in one sentence that says where. */
export function whenText({ on, events }: Watched, t: T): string {
  const or = (texts: string[]) => {
    const last = texts.at(-1) ?? "";
    return texts.length > 1 ? `${texts.slice(0, -1).join(", ")} ${t("or", "oder")} ${last}` : last;
  };
  const isThing = on.kind === "thing";
  const isOwn = ({ kind, what }: WatchEvent) =>
    isThing && kind === on.record?.kind && what !== "created";
  const said = (some: WatchEvent[], own: boolean) =>
    or(some.map((one) => watchEventText(one, own, t)));
  const own = events.filter(isOwn);
  const others = events.filter((one) => !isOwn(one));
  const parts = [
    own.length > 0 &&
      fill(
        t(
          "{what} (at the entry, or at one of its kind linked to it)",
          "{what} (beim Eintrag oder bei einem damit verknüpften seiner Art)",
        ),
        { what: said(own, true) },
      ),
    others.length > 0 &&
      (isThing
        ? fill(t("{what} (linked to the entry)", "{what} (verknüpft mit dem Eintrag)"), {
            what: said(others, false),
          })
        : said(others, false)),
  ].filter((one) => one !== false);
  return fill(t("When {this}", "Wenn {this}"), { this: or(parts) });
}

/** Why a watch starts no agent now, and what that means for what happens meanwhile. */
export function restsText(why: NonNullable<WorldWatch["agentRests"]>, t: T): string {
  const now =
    why === "paused"
      ? t(
          "It starts nothing right now, because the agent is paused.",
          "Gerade startet sie nichts, weil der Agent pausiert ist.",
        )
      : why === "only_by_hand"
        ? t(
            "It starts nothing right now, because the subscription the agent's model runs on only allows a person to start it.",
            "Gerade startet sie nichts, weil das Abo, über das das Modell des Agenten läuft, nur einen Start durch einen Menschen erlaubt.",
          )
        : t(
            "It starts nothing right now, because you may no longer have this agent started by itself.",
            "Gerade startet sie nichts, weil du diesen Agenten nicht mehr von selbst starten lassen darfst.",
          );
  const later = t(
    "What happens meanwhile is not caught up.",
    "Was inzwischen passiert, wird nicht nachgeholt.",
  );
  return `${now} ${later}`;
}

export const listText = (kind: string, openOnly: boolean, t: T) =>
  [watchedKinds(kind, t), openOnly && t("Only open", "Nur offene")].filter(Boolean).join(" · ");

export const linkText = ({ kind, open }: WatchLink, t: T) =>
  fill(t("Only while linked: {what}", "Nur solange verknüpft: {what}"), {
    what: open ? `${watchedKind(kind, t)} (${t("open", "offen")})` : watchedKind(kind, t),
  });

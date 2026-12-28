// What can be watched, and in which words: "tell me when an invoice is paid".
import { fill } from "@/components/connections/texts";
import type { WorldThing } from "@/lib/world-map-api";
import type { WatchEvent, WatchLink, WorldWatch } from "@/lib/world-watch-api";
import { eventText, inOrder, kindName, kindsLabel } from "./world-texts";

type T = (en: string, de: string) => string;

/** What a system tells of a kind. Not more: what is offered here has to happen. */
const EVENTS: Record<string, string[]> = {
  deal: ["created", "status_changed"],
  ticket: ["created", "status_changed"],
  order: ["created", "confirmed", "cancelled"],
  invoice: ["created", "confirmed", "paid", "cancelled"],
  task: ["created", "status_changed", "done", "cancelled"],
};
const eventsOf = (kind: string): WatchEvent[] =>
  (EVENTS[kind] ?? ["created"]).map((what) => ({ kind, what }));

export type WatchTarget =
  | { on: "thing"; thing: WorldThing; refId: string }
  | { on: "list"; listKind: string; openOnly: boolean };

export interface EventGroup {
  kind: string;
  /** Of the entry itself, not of what is linked to it. */
  own: boolean;
  events: WatchEvent[];
}

/** Nearly everything belongs to one of these. */
const HUBS = ["company", "person"];

/** What can be told of, by kind: at a thing itself, and at what is linked to it. `kinds`:
 *  those the person may see. Nothing: there is nothing to watch. */
export function eventGroups(target: WatchTarget, kinds: string[]): EventGroup[] {
  if (target.on === "list") {
    return [{ kind: target.listKind, own: false, events: eventsOf(target.listKind) }];
  }
  const { records, links, moreOf } = target.thing;
  const own = new Set(records.map((one) => one.kind));
  const linked = new Set([...links.map((one) => one.record.kind), ...moreOf]);
  const may = (kind: string) => kinds.includes(kind) && !own.has(kind);
  if (HUBS.some((kind) => own.has(kind))) kinds.filter(may).forEach((kind) => linked.add(kind));
  if (own.has("project") && may("task")) linked.add("task");
  const itself = [...own]
    .filter((kind) => !linked.has(kind))
    // It is there already.
    .map((kind) => ({
      kind,
      own: true,
      events: eventsOf(kind).filter(({ what }) => what !== "created"),
    }));
  const around = inOrder([...linked]).map((kind) => ({ kind, own: false, events: eventsOf(kind) }));
  return [...itself, ...around].filter(({ events }) => events.length > 0);
}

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
      // A kind or something that happens to it that this app does not know.
      return `${kindName(kind, t)}: ${eventText(what, t)}`;
  }
}

/** All of what a watch tells of, in one sentence. */
export function whenText({ on, events }: WorldWatch, t: T): string {
  const own = on.kind === "thing" ? on.record?.kind : undefined;
  const texts = events.map((one) =>
    watchEventText(one, one.kind === own && one.what !== "created", t),
  );
  const last = texts.pop() ?? "";
  const all = texts.length > 0 ? `${texts.join(", ")} ${t("or", "oder")} ${last}` : last;
  return fill(t("When {this}", "Wenn {this}"), { this: all });
}

export const listText = (kind: string, openOnly: boolean, t: T) =>
  [kindsLabel(kind, t), openOnly && t("Only open", "Nur offene")].filter(Boolean).join(" · ");

export const linkText = ({ kind, open }: WatchLink, t: T) =>
  fill(t("Only while linked: {what}", "Nur solange verknüpft: {what}"), {
    what: open ? `${kindName(kind, t)} (${t("open", "offen")})` : kindName(kind, t),
  });

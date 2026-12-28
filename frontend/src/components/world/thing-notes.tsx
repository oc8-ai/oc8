// What people and agents wrote at the records of a thing: their word, never a
// fact of a system. Shown as text, whatever stands in it.
import { useId, useRef, type FormEvent } from "react";
import { toast } from "sonner";

import { fill } from "@/components/connections/texts";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { useConfirm } from "@/hooks/use-confirm";
import { ApiError } from "@/lib/api";
import { refusalCode } from "@/lib/data-rights-api";
import { useLang, useT } from "@/lib/i18n";
import {
  LONGEST_NOTE,
  useDeleteNote,
  useNoteDraft,
  useWriteNote,
  type WorldNote,
  type WorldThing,
} from "@/lib/world-map-api";
import { sharedFromText } from "./own-texts";
import { BUTTON, LIST, Note, Section } from "./thing-parts";
import {
  busyText,
  formatCount,
  formatWhen,
  nothingText,
  problemText,
  recordName,
  silentIn,
  silentText,
} from "./world-texts";

type T = (en: string, de: string) => string;

function refusalText(error: unknown, t: T): string {
  switch (refusalCode(error)) {
    // The length is known before; what is left is what the server found in it.
    case "bad_note":
      return t(
        "This note cannot be saved. It may hold no password, key or access code, because others read it.",
        "Diese Notiz lässt sich nicht speichern. Sie darf kein Passwort, keinen Schlüssel und keinen Zugangscode enthalten, weil andere sie lesen.",
      );
    case "not_yours":
      return t("You may not delete this note.", "Diese Notiz darfst du nicht löschen.");
    case "nothing_to_see": {
      const silent = silentIn(error);
      return silent.length > 0 ? `${nothingText(t)} ${silentText(silent, t)}` : nothingText(t);
    }
    default:
      return error instanceof ApiError && error.status === 429 ? busyText(t) : problemText(null, t);
  }
}

function authorOf({ byAgent, agent, person }: WorldNote, t: T): string {
  if (!byAgent) return person ?? t("Somebody", "Jemand");
  return agent ? `${agent} · ${t("Agent", "Agent")}` : t("An agent", "Ein Agent");
}

/** `refId`: what the page was opened with; a new note is kept at that record. */
export function NotesSection({ thing, refId }: { thing: WorldThing; refId: string }) {
  const t = useT();
  const { lang } = useLang();
  const { confirm, ConfirmDialog } = useConfirm();
  const erase = useDeleteNote(refId);
  // Where the focus goes when the button it was on is gone.
  const list = useRef<HTMLDivElement>(null);
  const { notes, moreNotes } = thing;

  const remove = async ({ id, mine, sharedFrom }: WorldNote) => {
    const isTakenBack = mine && !!sharedFrom;
    const yes = await confirm({
      title: isTakenBack
        ? t("Take back what you shared?", "Zurücknehmen, was du geteilt hast?")
        : t("Delete this note?", "Diese Notiz löschen?"),
      description: sharedFrom
        ? t(
            "It is then gone for everybody. This does not reach answers already given, what an agent has remembered, and older backups.",
            "Es ist dann für alle weg. Das erreicht nicht: schon gegebene Antworten, was sich ein Agent gemerkt hat, und ältere Sicherungen.",
          )
        : t(
            "It is then gone for everybody. This cannot be taken back.",
            "Sie ist dann für alle weg. Das lässt sich nicht zurücknehmen.",
          ),
      confirmLabel: isTakenBack ? t("Take back", "Zurücknehmen") : t("Delete", "Löschen"),
      cancelLabel: t("Cancel", "Abbrechen"),
    });
    if (!yes) return;
    try {
      await erase.mutateAsync(id);
      list.current?.focus({ preventScroll: true });
    } catch (error) {
      toast.error(refusalText(error, t));
    }
  };
  return (
    <Section title={t("Notes", "Notizen")}>
      <div ref={list} tabIndex={-1} className="outline-none">
        {notes.length > 0 && (
          <ul className={LIST}>
            {notes.map((one) => (
              <li key={one.id} className="space-y-1 py-2 first:pt-0 last:pb-0">
                <p className="whitespace-pre-line text-sm [overflow-wrap:anywhere]">{one.text}</p>
                <div className="flex items-baseline justify-between gap-3">
                  <span className="min-w-0 text-xs text-muted-foreground [overflow-wrap:anywhere]">
                    {[
                      authorOf(one, t),
                      one.sharedFrom && sharedFromText(one.sharedFrom, t),
                      formatWhen(one.at, lang),
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </span>
                  {one.mayDelete && (
                    <button
                      type="button"
                      aria-disabled={erase.isPending}
                      aria-label={
                        one.mine && one.sharedFrom
                          ? t("Take back what you shared", "Zurücknehmen, was du geteilt hast")
                          : fill(t("Delete note by {name}", "Notiz von {name} löschen"), {
                              name: authorOf(one, t),
                            })
                      }
                      onClick={() => !erase.isPending && void remove(one)}
                      className={BUTTON}
                    >
                      {one.mine && one.sharedFrom
                        ? t("Take back", "Zurücknehmen")
                        : t("Delete", "Löschen")}
                    </button>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>
      {moreNotes && (
        <Note>
          {t("Only the newest notes are shown.", "Nur die neuesten Notizen werden angezeigt.")}
        </Note>
      )}
      <NewNote thing={thing} refId={refId} />
      {ConfirmDialog}
    </Section>
  );
}

function NewNote({ thing, refId }: { thing: WorldThing; refId: string }) {
  const t = useT();
  const { lang } = useLang();
  const id = useId();
  const [text, setText] = useNoteDraft(refId);
  const write = useWriteNote(refId);
  const words = text.trim();
  // As the server counts: characters, not halves of them.
  const over = [...words].length - LONGEST_NOTE;
  const isReady = words !== "" && over <= 0;
  const at =
    thing.records.length > 1 ? thing.records.find((record) => record.refId === refId) : undefined;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!isReady || write.isOnItsWay()) return;
    try {
      await write.mutateAsync(words);
      // What was typed since is not in it.
      setText((now) => (now === text ? "" : now));
    } catch {
      // Said below; the text stays.
    }
  };
  return (
    <form onSubmit={(event) => void submit(event)} className="space-y-2">
      <label htmlFor={id} className="text-xs font-medium">
        {t("New note", "Neue Notiz")}
      </label>
      <Textarea
        id={id}
        rows={2}
        value={text}
        onChange={(event) => setText(() => event.target.value)}
        aria-describedby={`${id}-who`}
        aria-invalid={over > 0}
      />
      <p id={`${id}-who`} className="text-xs text-muted-foreground [overflow-wrap:anywhere]">
        {at
          ? fill(
              t(
                "The note is kept at {record}. Whoever may see that can read it.",
                "Die Notiz steht bei {record}. Wer das sehen darf, kann sie lesen.",
              ),
              { record: recordName(at) },
            )
          : t(
              "Whoever may see this entry can read the note.",
              "Wer diesen Eintrag sehen darf, kann die Notiz lesen.",
            )}
      </p>
      {over > 0 && (
        <p role="status" className="text-xs text-destructive">
          {fill(t("{n} characters too long", "{n} Zeichen zu lang"), {
            n: formatCount(over, lang),
          })}
        </p>
      )}
      {write.isError && (
        <p role="alert" className="text-sm text-destructive">
          {refusalText(write.error, t)}
        </p>
      )}
      <Button
        type="submit"
        variant="outline"
        // Not `disabled`: that would take the focus away.
        aria-disabled={!isReady || write.isSaving}
        className="aria-disabled:opacity-50"
      >
        {t("Save note", "Notiz speichern")}
      </Button>
    </form>
  );
}

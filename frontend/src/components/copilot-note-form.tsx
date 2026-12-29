import { useId, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { ApiError } from "@/lib/api";
import { useT } from "@/lib/i18n";
import {
  useCreateCopilotNote,
  useUpdateCopilotNote,
  type CopilotNoteDTO,
  type CopilotNoteFields,
} from "@/lib/hooks-copilot";
import { givenTitle } from "@/lib/note-title";

const TITLE_LENGTH = 80;

/** The last day a note holds on, as a date field has it, in the browser's zone. */
function lastDay(expiresAt: string | null | undefined): string {
  if (!expiresAt) return "";
  const last = new Date(new Date(expiresAt).getTime() - 1);
  const two = (n: number) => String(n).padStart(2, "0");
  return `${last.getFullYear()}-${two(last.getMonth() + 1)}-${two(last.getDate())}`;
}

/** The end of that day. */
function endOf(day: string): string | null {
  if (!day) return null;
  const [year, month, date] = day.split("-").map(Number);
  return new Date(year, month - 1, date + 1).toISOString();
}

interface Refusal {
  code?: string;
  notes: Pick<CopilotNoteDTO, "id" | "content">[];
}

function refusalOf(error: unknown): Refusal {
  const body = error instanceof ApiError ? error.body : undefined;
  const detail = (body as { detail?: Partial<Refusal> } | undefined)?.detail;
  return { code: detail?.code, notes: Array.isArray(detail?.notes) ? detail.notes : [] };
}

/** Writes a note in Oscar's memory of the person, or changes `note`: only what differs
 *  is sent. A similar note is shown before anything is saved. */
export function CopilotNoteForm({ note, onDone }: { note?: CopilotNoteDTO; onDone: () => void }) {
  const t = useT();
  const create = useCreateCopilotNote();
  const update = useUpdateCopilotNote();
  const id = useId();
  const [content, setContent] = useState(note?.content ?? "");
  const [title, setTitle] = useState(givenTitle(note) ?? "");
  const [always, setAlways] = useState(note?.kind === "always");
  const [day, setDay] = useState(lastDay(note?.expiresAt));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const refusal = refusalOf(error);

  async function save(decision: { replaces?: string[]; keepBoth?: boolean } = {}) {
    const fields: CopilotNoteFields = {};
    if (content.trim() !== (note?.content ?? "")) fields.content = content.trim();
    if (title.trim() !== (givenTitle(note) ?? "")) fields.title = title.trim() || null;
    if (always !== (note?.kind === "always")) fields.kind = always ? "always" : "lookup";
    if (day !== lastDay(note?.expiresAt)) fields.expiresAt = endOf(day);
    if (note && Object.keys(fields).length === 0) return onDone();
    setSaving(true);
    setError(null);
    try {
      if (note) await update.mutateAsync({ id: note.id, ...fields });
      else await create.mutateAsync({ ...fields, content: content.trim(), ...decision });
      onDone();
    } catch (e) {
      setError(e);
    } finally {
      setSaving(false);
    }
  }

  function message(): string {
    if (refusal.code === "similar_notes") {
      return t(
        "There is a similar note. Nothing is saved yet.",
        "Es gibt schon eine ähnliche Notiz. Noch ist nichts gespeichert.",
      );
    }
    if (refusal.code === "always_full") {
      return t(
        "At most 20 notes and 2,000 characters can always be present. Shorten or merge some, or have this one looked up.",
        "Höchstens 20 Notizen und 2.000 Zeichen können immer dabei sein. Kürze oder verbinde welche, oder lass diese nachschlagen.",
      );
    }
    if (error instanceof ApiError && (error.status === 422 || error.status === 409)) {
      return error.message;
    }
    return t("Couldn't save the note.", "Die Notiz konnte nicht gespeichert werden.");
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    void save();
  }

  return (
    <form onSubmit={submit} className="space-y-3 text-sm">
      <div className="space-y-1">
        <label htmlFor={`${id}-content`} className="text-xs text-muted-foreground">
          {t("Note", "Notiz")}
        </label>
        <Textarea
          id={`${id}-content`}
          value={content}
          onChange={(e) => setContent(e.target.value)}
          rows={3}
          maxLength={4000}
        />
      </div>
      <div className="space-y-1">
        <label htmlFor={`${id}-title`} className="text-xs text-muted-foreground">
          {t("Title", "Titel")}
        </label>
        <Input
          id={`${id}-title`}
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          maxLength={TITLE_LENGTH}
          placeholder={t("The first line", "Die erste Zeile")}
        />
      </div>
      <div className="space-y-1">
        <label htmlFor={`${id}-day`} className="text-xs text-muted-foreground">
          {t("Valid until", "Gültig bis")}
        </label>
        <Input id={`${id}-day`} type="date" value={day} onChange={(e) => setDay(e.target.value)} />
      </div>
      <div className="flex items-start gap-2">
        <Checkbox
          id={`${id}-always`}
          checked={always}
          onCheckedChange={(checked) => setAlways(checked === true)}
          aria-describedby={`${id}-always-hint`}
          className="mt-0.5"
        />
        <div>
          <label htmlFor={`${id}-always`}>{t("Always present", "Immer dabei")}</label>
          <p id={`${id}-always-hint`} className="text-xs text-muted-foreground">
            {t(
              "Oscar has it in full in every conversation. Of the others he sees the title and looks them up.",
              "Oscar hat sie in jedem Gespräch vollständig vor sich. Von den anderen sieht er den Titel und schlägt nach.",
            )}
          </p>
        </div>
      </div>

      {error != null && (
        <div role="alert" className="space-y-2 text-xs text-[color:var(--status-error)]">
          <p>{message()}</p>
          {refusal.notes.length > 0 && (
            <ul className="space-y-1">
              {refusal.notes.map((other) => (
                <li
                  key={other.id}
                  className="flex items-start justify-between gap-2 rounded-md border border-border/60 p-2 text-foreground"
                >
                  <span className="min-w-0 whitespace-pre-wrap break-words">{other.content}</span>
                  {!note && (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={saving}
                      onClick={() => void save({ replaces: [other.id] })}
                    >
                      {t("Replace", "Ersetzen")}
                    </Button>
                  )}
                </li>
              ))}
            </ul>
          )}
          {refusal.code === "similar_notes" && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="text-foreground"
              disabled={saving}
              onClick={() => void save({ keepBoth: true })}
            >
              {t("Keep both", "Beide behalten")}
            </Button>
          )}
        </div>
      )}

      <div className="flex gap-2">
        <Button type="submit" size="sm" disabled={saving || !content.trim()}>
          {t("Save", "Speichern")}
        </Button>
        <Button type="button" size="sm" variant="ghost" disabled={saving} onClick={onDone}>
          {t("Cancel", "Abbrechen")}
        </Button>
      </div>
    </form>
  );
}

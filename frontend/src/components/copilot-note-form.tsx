import { useId, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useT } from "@/lib/i18n";
import {
  useCreateCopilotNote,
  useUpdateCopilotNote,
  type CopilotNoteDTO,
  type CopilotNoteFields,
} from "@/lib/hooks-copilot";
import { noteErrorText, noteRefusal } from "@/lib/note-error";
import { givenTitle } from "@/lib/note-title";

const TITLE_LENGTH = 80;

/** Writes a note in Oscar's memory of the person, or changes `note`: only what differs
 *  is sent, or all of it for one that replaces another. A similar note is shown before
 *  anything is saved. */
export function CopilotNoteForm({ note, onDone }: { note?: CopilotNoteDTO; onDone: () => void }) {
  const t = useT();
  const create = useCreateCopilotNote();
  const update = useUpdateCopilotNote();
  const id = useId();
  const [content, setContent] = useState(note?.content ?? "");
  const [title, setTitle] = useState(givenTitle(note) ?? "");
  const [always, setAlways] = useState(note?.kind === "always");
  const [day, setDay] = useState(note?.lastDay ?? "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const refusal = noteRefusal(error);

  async function save(decision: { replaces?: string[]; keepBoth?: boolean } = {}) {
    const fields: CopilotNoteFields = {};
    if (content.trim() !== (note?.content ?? "")) fields.content = content.trim();
    const all = decision.replaces !== undefined;
    if (all || title.trim() !== (givenTitle(note) ?? "")) fields.title = title.trim() || null;
    if (all || always !== (note?.kind === "always")) fields.kind = always ? "always" : "lookup";
    if (all || day !== (note?.lastDay ?? "")) fields.lastDay = day || null;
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
          <p>{noteErrorText(t, error)}</p>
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

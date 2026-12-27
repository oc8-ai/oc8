// Types an entry, or changes one that was typed. What everybody will see comes first; the
// address and the member only say who it is, and nothing gives them out again.
import { useId, useRef, useState, type FormEvent, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useShown } from "@/hooks/use-shown";
import { useChangeEntry, type DirectoryEntry, type TypedEntry } from "@/lib/directory-api";
import { useMay } from "@/lib/governance-hooks";
import { useT } from "@/lib/i18n";
import { useAssignees } from "@/lib/roles-hooks";
import {
  entryErrorText,
  fieldErrors,
  nameMissingText,
  type Field,
  type FieldErrors,
} from "./directory-texts";

/** What the server takes. */
const LONGEST = 200;
const LONGEST_MAIL = 320;

const NOBODY = "none";
const ORDER: Field[] = ["name", "department", "jobTitle", "mail", "memberId"];

/** `entry` null: a new one. */
export function EntryDialog({
  entry,
  onClose,
  onClosed,
}: {
  entry: DirectoryEntry | null;
  onClose: () => void;
  /** Puts the focus back. */
  onClosed: () => void;
}) {
  const t = useT();
  const id = useId();
  const form = useRef<HTMLFormElement>(null);
  const shown = useShown();
  const mayListMembers = useMay()("member:view");
  const members = useAssignees(mayListMembers);
  const change = useChangeEntry(() => shown.current && onClose());
  const saving = useRef(false);
  // Not while it is being saved: if that fails, what was typed would be lost, and nobody told.
  const close = () => !saving.current && onClose();
  const before = {
    name: entry?.name ?? "",
    department: entry?.department ?? "",
    jobTitle: entry?.jobTitle ?? "",
    mail: "",
    memberId: "",
  };
  const [typed, setTyped] = useState<Record<Field, string>>(before);
  const [errors, setErrors] = useState<FieldErrors>({});
  const [failure, setFailure] = useState<string | null>(null);

  const idOf = (field: Field) => `${id}-${field}`;
  const set = (field: Field) => (event: { target: { value: string } }) => {
    setTyped((now) => ({ ...now, [field]: event.target.value }));
    setErrors((now) => ({ ...now, [field]: undefined }));
  };
  const tell = (wrong: FieldErrors) => {
    setErrors(wrong);
    const first = ORDER.find((field) => wrong[field]);
    if (first) form.current?.querySelector<HTMLElement>(`[name="${first}"]`)?.focus();
  };

  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (saving.current) return;
    setFailure(null);
    if (!typed.name.trim()) return tell({ name: nameMissingText(t) });
    const now: TypedEntry = {
      name: typed.name.trim(),
      department: typed.department.trim() || null,
      jobTitle: typed.jobTitle.trim() || null,
      mail: typed.mail.trim() || null,
      memberId: typed.memberId === NOBODY ? null : typed.memberId || null,
    };
    // Of one that is there, what is left out stays: its address is not known here.
    const changed = ORDER.filter((field) => typed[field] !== before[field]);
    if (entry && changed.length === 0) return onClose();
    saving.current = true;
    try {
      await change.mutateAsync(
        entry
          ? {
              id: entry.id,
              change: Object.fromEntries(changed.map((field) => [field, now[field]])),
            }
          : { add: now },
      );
    } catch (error) {
      const wrong = fieldErrors(error, t);
      if (Object.keys(wrong).length > 0) tell(wrong);
      else setFailure(entryErrorText(error, t));
    } finally {
      saving.current = false;
    }
  };

  /** What the control of a field needs, also so that its sentence is read out with it. */
  const control = (field: Field, help = false) => ({
    id: idOf(field),
    name: field,
    value: typed[field],
    onChange: set(field),
    "aria-invalid": errors[field] ? true : undefined,
    "aria-describedby": errors[field]
      ? `${idOf(field)}-error`
      : help
        ? `${idOf(field)}-help`
        : undefined,
  });
  const row = (field: Field, label: string, input: ReactNode, help?: string) => (
    <div className="space-y-1">
      <label htmlFor={idOf(field)} className="text-sm font-medium">
        {label}
      </label>
      {input}
      {errors[field] && (
        <p id={`${idOf(field)}-error`} className="text-xs text-destructive">
          {errors[field]}
        </p>
      )}
      {help && (
        <p id={`${idOf(field)}-help`} className="text-xs text-muted-foreground">
          {help}
        </p>
      )}
    </div>
  );
  const cut = members.data && members.data.totalCount > members.data.items.length;

  return (
    <Dialog open onOpenChange={(open) => !open && close()}>
      <DialogContent
        className="max-h-[90dvh] max-w-lg overflow-y-auto"
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          onClosed();
        }}
      >
        <DialogHeader>
          <DialogTitle>
            {entry
              ? t("Change the entry", "Eintrag ändern")
              : t("Add somebody", "Person eintragen")}
          </DialogTitle>
          <DialogDescription>
            {t(
              "Name, department and job title are what everybody sees.",
              "Name, Abteilung und Position sehen alle.",
            )}
          </DialogDescription>
        </DialogHeader>
        <form ref={form} noValidate onSubmit={(event) => void save(event)} className="space-y-4">
          {row(
            "name",
            t("Name", "Name"),
            <Input {...control("name")} required maxLength={LONGEST} autoComplete="off" />,
          )}
          {row(
            "department",
            t("Department", "Abteilung"),
            <Input {...control("department")} maxLength={LONGEST} autoComplete="off" />,
          )}
          {row(
            "jobTitle",
            t("Job title", "Position"),
            <Input {...control("jobTitle")} maxLength={LONGEST} autoComplete="off" />,
          )}
          {row(
            "mail",
            t("Email", "E-Mail"),
            <Input
              {...control("mail", true)}
              type="email"
              maxLength={LONGEST_MAIL}
              autoComplete="off"
            />,
            [
              t(
                "Optional. It only says who this is, so that nobody is listed twice. It is never shown to others.",
                "Freiwillig. Sie sagt nur, wer das ist, damit niemand doppelt dasteht. Anderen wird sie nie gezeigt.",
              ),
              entry &&
                t(
                  "An address that was saved stays if you type nothing here.",
                  "Eine gespeicherte Adresse bleibt, wenn du hier nichts eingibst.",
                ),
            ]
              .filter(Boolean)
              .join(" "),
          )}
          {mayListMembers &&
            row(
              "memberId",
              t("In oc8", "In oc8"),
              <select
                {...control("memberId", true)}
                className="w-full min-w-0 rounded-md border border-border bg-background px-3 py-2 text-sm"
              >
                {entry && <option value="">{t("Leave as it is", "So lassen")}</option>}
                <option value={entry ? NOBODY : ""}>{t("Nobody", "Niemand")}</option>
                {members.data?.items.map((one) => (
                  <option key={one.id} value={one.id}>
                    {one.displayName}
                  </option>
                ))}
              </select>,
              [
                t(
                  "Optional. Choose who this is in oc8. Others are not told.",
                  "Freiwillig. Wähle, wer das in oc8 ist. Andere erfahren es nicht.",
                ),
                cut &&
                  t(
                    "Not everybody fits in this list. If somebody is missing, type their email address.",
                    "Nicht alle passen in diese Liste. Fehlt jemand, gib die E-Mail-Adresse ein.",
                  ),
              ]
                .filter(Boolean)
                .join(" "),
            )}
          {failure && (
            <p role="alert" className="text-sm text-destructive">
              {failure}
            </p>
          )}
          <div className="flex flex-wrap justify-end gap-2">
            <Button
              type="button"
              variant="outline"
              aria-disabled={change.isPending}
              className="aria-disabled:opacity-50"
              onClick={close}
            >
              {t("Cancel", "Abbrechen")}
            </Button>
            {/* Not `disabled`: that would take the focus away. */}
            <Button
              type="submit"
              aria-disabled={change.isPending}
              className="aria-disabled:opacity-50"
            >
              {t("Save", "Speichern")}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}

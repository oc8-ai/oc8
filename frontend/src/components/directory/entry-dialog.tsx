// Types an entry, or changes one that was typed. What everybody will see comes first; the
// member only says who it is, and nothing gives that out again.
import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { toast } from "sonner";

import { fill } from "@/components/connections/texts";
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
import {
  useChangeEntry,
  useReadDirectoryAnew,
  type DirectoryEntry,
  type TypedEntry,
} from "@/lib/directory-api";
import { useMay } from "@/lib/governance-hooks";
import { useT } from "@/lib/i18n";
import { useAssignees, type RoleAssignee } from "@/lib/roles-hooks";
import {
  entryErrorText,
  fieldErrors,
  isRefused,
  nameMissingText,
  notKnownText,
  type Field,
  type FieldErrors,
} from "./directory-texts";

/** What the server takes. */
const LONGEST = 200;

const NOBODY = "none";
const ORDER: Field[] = ["name", "department", "jobTitle", "memberId"];

/** Two of the same name are told apart by what they sign in with. */
function namesOf(members: RoleAssignee[]) {
  const names = members.map((one) => one.displayName || one.subject);
  return members.map((one, at) => {
    const same = names.filter((name) => name === names[at]).length > 1;
    return { id: one.id, name: same ? `${names[at]} (${one.email || one.subject})` : names[at] };
  });
}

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
  const readAnew = useReadDirectoryAnew();
  const close = () => {
    if (saving.current) {
      toast.warning(notKnownText(!entry, t));
      void readAnew();
    }
    onClose();
  };
  const before = {
    name: entry?.name ?? "",
    department: entry?.department ?? "",
    jobTitle: entry?.jobTitle ?? "",
    memberId: "",
  };
  const [typed, setTyped] = useState<Record<Field, string>>(before);
  const [errors, setErrors] = useState<FieldErrors>({});
  const [failure, setFailure] = useState<string | null>(null);
  /** A new entry may have been saved: once more, and it could be there twice. */
  const [mayBeThere, setMayBeThere] = useState(false);
  const leave = useRef<HTMLButtonElement>(null);
  // The button that had the focus is gone.
  useEffect(() => {
    if (mayBeThere) leave.current?.focus();
  }, [mayBeThere]);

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
    if (saving.current || mayBeThere) return;
    setFailure(null);
    if (!typed.name.trim()) return tell({ name: nameMissingText(t) });
    const now: TypedEntry = {
      name: typed.name.trim(),
      department: typed.department.trim() || null,
      jobTitle: typed.jobTitle.trim() || null,
      memberId: typed.memberId === NOBODY ? null : typed.memberId || null,
    };
    // Of one that is there, what is left out stays: who it is in oc8 is not known here.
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
      if (!shown.current) {
        if (!isRefused(error)) toast.warning(notKnownText(!entry, t));
        else {
          const text = entry
            ? t(
                "The change to {name} was not saved.",
                "Die Änderung an {name} wurde nicht gespeichert.",
              )
            : t(
                "The entry for {name} was not saved.",
                "Der Eintrag für {name} wurde nicht gespeichert.",
              );
          toast.error(fill(text, { name: now.name }));
        }
        return;
      }
      const wrong = fieldErrors(error, t);
      if (Object.keys(wrong).length > 0) tell(wrong);
      else if (isRefused(error)) setFailure(entryErrorText(error, t));
      else {
        setFailure(notKnownText(!entry, t));
        setMayBeThere(!entry);
      }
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
                {namesOf(members.data?.items ?? []).map((one) => (
                  <option key={one.id} value={one.id}>
                    {one.name}
                  </option>
                ))}
              </select>,
              [
                t(
                  "Optional. Choose who this is in oc8. Others are not told.",
                  "Freiwillig. Wähle, wer das in oc8 ist. Andere erfahren es nicht.",
                ),
                cut && t("Not everybody fits in this list.", "Nicht alle passen in diese Liste."),
                members.isError &&
                  t("The list could not be loaded.", "Die Liste konnte nicht geladen werden."),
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
            <Button ref={leave} type="button" variant="outline" onClick={close}>
              {mayBeThere
                ? t("Look in the list", "In der Liste nachsehen")
                : t("Cancel", "Abbrechen")}
            </Button>
            {!mayBeThere && (
              <Button
                type="submit"
                // Not `disabled`: that would take the focus away.
                aria-disabled={change.isPending}
                className="aria-disabled:opacity-50"
              >
                {t("Save", "Speichern")}
              </Button>
            )}
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}

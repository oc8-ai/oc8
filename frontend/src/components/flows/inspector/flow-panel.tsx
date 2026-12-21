// The flow's own fields, shown while no stage is selected: its id (fixed once
// published; "Save as new flow" forks it under another), the department it
// starts from, and what starts it besides a person (`FlowStarts`).

import { CopyPlus } from "lucide-react";
import { useState } from "react";

import { DepartmentSelect, FIELD, HINT, type Option } from "@/components/flows/inspector/fields";
import { FlowStarts } from "@/components/flows/inspector/flow-starts";
import { useT } from "@/lib/i18n";

/** A flow id as typed: lowercase, words joined by '-'. */
function flowIdOf(typed: string): string {
  return typed
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .slice(0, 60);
}

/** The id with no '-' at either end, as it is kept once typed. */
const trimmed = (id: string) => id.replace(/^-+|-+$/g, "");

export function FlowPanel({
  id,
  flowId = null,
  published = false,
  fromDepartmentId,
  isNew,
  departments,
  takenIds,
  publishing,
  blocked,
  mayManageTriggers = false,
  onChange,
  onSaveAsNew,
}: {
  id: string;
  /** The flow's id on the server; null for one never published. */
  flowId?: string | null;
  /** Whether it has a published version, which its triggers start. */
  published?: boolean;
  fromDepartmentId: string;
  /** A flow not yet published: its id can still be chosen. */
  isNew: boolean;
  departments: Option[];
  /** The ids of the tenant's flows, which a new flow cannot take. */
  takenIds: Set<string>;
  publishing: boolean;
  /** How many problems keep the draft from publishing, under any id. */
  blocked: number;
  /** Whether the reader may set up this flow's triggers. */
  mayManageTriggers?: boolean;
  onChange: (over: {
    id?: string;
    name?: string;
    fromDepartmentId?: string;
    event?: string;
  }) => void;
  onSaveAsNew?: (id: string) => void;
}) {
  const t = useT();
  return (
    <div data-testid="flow-panel" className="grid gap-3 text-sm">
      <label data-field-key="flowId" className="grid gap-1.5">
        <span>{t("Flow id", "Flow-ID")}</span>
        <input
          aria-label={t("Flow id", "Flow-ID")}
          value={id}
          readOnly={!isNew}
          placeholder={isNew ? t("customer-onboarding", "kunden-onboarding") : undefined}
          onChange={(e) => {
            const next = flowIdOf(e.target.value);
            onChange({ id: next, name: next });
          }}
          onBlur={() => {
            if (isNew && trimmed(id) !== id) onChange({ id: trimmed(id), name: trimmed(id) });
          }}
          className={`${FIELD} font-mono text-xs read-only:bg-muted/40 read-only:text-muted-foreground`}
        />
        <span className={HINT}>
          {isNew
            ? t(
                "Lowercase letters, digits, '-' and '_'. It cannot change once published.",
                "Kleinbuchstaben, Ziffern, '-' und '_'. Nach dem Veröffentlichen bleibt sie fest.",
              )
            : t(
                "A published flow keeps its id. To use another, save it as a new flow.",
                "Ein veröffentlichter Flow behält seine ID. Für eine andere speichere ihn als neuen Flow.",
              )}
        </span>
        {isNew && id && takenIds.has(id) && (
          <span role="alert" className="text-[11px] text-[color:var(--status-error)]">
            {t("A flow with this id already exists.", "Einen Flow mit dieser ID gibt es schon.")}
          </span>
        )}
      </label>
      <label data-field-key="fromDepartment" className="grid gap-1.5">
        <span>{t("From department", "Von Abteilung")}</span>
        <DepartmentSelect
          label={t("From department", "Von Abteilung")}
          value={fromDepartmentId}
          onChange={(fromDepartmentId) => onChange({ fromDepartmentId })}
          departments={departments}
        />
      </label>
      {onSaveAsNew && (
        <SaveAsNew
          current={id}
          takenIds={takenIds}
          publishing={publishing}
          blocked={blocked}
          onSave={onSaveAsNew}
        />
      )}
      <FlowStarts flowId={flowId} published={published} mayManageTriggers={mayManageTriggers} />
    </div>
  );
}

/** Publish the draft as another flow, under an id asked for here. */
function SaveAsNew({
  current,
  takenIds,
  publishing,
  blocked,
  onSave,
}: {
  current: string;
  takenIds: Set<string>;
  publishing: boolean;
  blocked: number;
  onSave: (id: string) => void;
}) {
  const t = useT();
  const [typed, setTyped] = useState<string | null>(null);
  if (typed === null) {
    return (
      <button
        type="button"
        onClick={() => setTyped("")}
        className="inline-flex items-center gap-1 self-start rounded-md border border-border px-2.5 py-1 text-xs transition hover:bg-muted/40"
      >
        <CopyPlus className="h-3.5 w-3.5" aria-hidden />{" "}
        {t("Save as new flow…", "Als neuen Flow speichern…")}
      </button>
    );
  }
  const id = trimmed(typed);
  const problem = !id
    ? null
    : id === current || takenIds.has(id)
      ? t("A flow with this id already exists.", "Einen Flow mit dieser ID gibt es schon.")
      : null;
  return (
    <form
      className="grid gap-1.5 rounded-md border border-border p-2"
      onSubmit={(e) => {
        e.preventDefault();
        if (id && !problem && blocked === 0) onSave(id);
      }}
    >
      <label className="grid gap-1.5">
        <span>{t("New flow id", "Neue Flow-ID")}</span>
        <input
          aria-label={t("New flow id", "Neue Flow-ID")}
          value={typed}
          autoFocus
          onChange={(e) => setTyped(flowIdOf(e.target.value))}
          className={`${FIELD} font-mono text-xs`}
        />
      </label>
      {problem && (
        <span role="alert" className="text-[11px] text-[color:var(--status-error)]">
          {problem}
        </span>
      )}
      <span className={HINT}>
        {t(
          "Publishes what you see as a new flow at version 1.0.0; this flow stays as it is.",
          "Veröffentlicht, was du siehst, als neuen Flow in Version 1.0.0; dieser Flow bleibt, wie er ist.",
        )}
      </span>
      <div className="flex gap-1.5">
        <button
          type="submit"
          disabled={!id || problem !== null || blocked > 0 || publishing}
          aria-describedby="flow-problems"
          className="rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground disabled:opacity-50"
        >
          {blocked > 0
            ? t(
                `Publish as new flow (${blocked} to fix)`,
                `Als neuen Flow veröffentlichen (${blocked} zu beheben)`,
              )
            : t("Publish as new flow", "Als neuen Flow veröffentlichen")}
        </button>
        <button
          type="button"
          onClick={() => setTyped(null)}
          className="rounded-md border border-border px-2.5 py-1 text-xs"
        >
          {t("Cancel", "Abbrechen")}
        </button>
      </div>
    </form>
  );
}

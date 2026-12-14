// The caller's own skill set for their Copilot (GET /copilot/skills): the
// organisation's skills they switch on for themselves, and skills they write.
// Both reach the Copilot in their own chats only; what they write is private.
import { useState } from "react";
import { Pencil, Plus, Trash2 } from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { ApiError } from "@/lib/api";
import {
  useChooseOrganisationSkill,
  useDeleteOwnSkill,
  useMyCopilotSkills,
  useSaveOwnSkill,
  type CopilotOrganisationSkillDTO,
  type CopilotOwnSkillDTO,
  type OwnSkillInput,
} from "@/lib/hooks-copilot";
import { useT } from "@/lib/i18n";

/** The server's own sentence for a refused skill, else the error's text. */
function refusal(err: unknown, fallback: string): string {
  if (err instanceof ApiError) {
    const detail = (err.body as { detail?: { message?: unknown } } | undefined)?.detail;
    if (typeof detail?.message === "string") return detail.message;
  }
  return err instanceof Error ? err.message : fallback;
}

function OrganisationRow({ skill }: { skill: CopilotOrganisationSkillDTO }) {
  const t = useT();
  const choose = useChooseOrganisationSkill();
  const forEveryone = skill.state === "everyone";
  return (
    <li className="flex items-start gap-3 rounded-xl bg-muted px-3 py-2">
      <div className="min-w-0 flex-1">
        <div className="truncate text-sm">{skill.name}</div>
        {skill.description && (
          <div className="line-clamp-2 text-xs text-muted-foreground">{skill.description}</div>
        )}
        {forEveryone ? (
          <div className="mt-0.5 text-xs text-muted-foreground">
            {t("On for everyone in your organisation.", "Für alle in deiner Organisation an.")}
          </div>
        ) : (
          skill.systems.length > 0 && (
            <div className="mt-0.5 text-xs text-muted-foreground">
              {t(
                `Uses ${skill.systems.join(", ")}: works where you may use it.`,
                `Nutzt ${skill.systems.join(", ")}: funktioniert, wo du es nutzen darfst.`,
              )}
            </div>
          )
        )}
      </div>
      <Switch
        checked={skill.state !== "off"}
        disabled={forEveryone || choose.isPending}
        onCheckedChange={(enabled) =>
          choose.mutate(
            { skillId: skill.skillId, enabled },
            {
              onError: (err) =>
                toast.error(
                  refusal(
                    err,
                    t("Could not change the skill.", "Skill konnte nicht geändert werden."),
                  ),
                ),
            },
          )
        }
        aria-label={t(`Use ${skill.name} in my Copilot`, `${skill.name} in meinem Copilot nutzen`)}
      />
    </li>
  );
}

const EMPTY: OwnSkillInput = { name: "", description: "", instructions: "" };

function OwnSkillForm({ skill, onDone }: { skill: CopilotOwnSkillDTO | null; onDone: () => void }) {
  const t = useT();
  const save = useSaveOwnSkill();
  const [form, setForm] = useState<OwnSkillInput>(
    skill
      ? { name: skill.name, description: skill.description, instructions: skill.instructions }
      : EMPTY,
  );
  const ready = form.name.trim() !== "" && form.instructions.trim() !== "";
  const submit = async () => {
    try {
      await save.mutateAsync({ id: skill?.id, ...form });
      onDone();
    } catch (err) {
      toast.error(
        refusal(err, t("Could not save the skill.", "Skill konnte nicht gespeichert werden.")),
      );
    }
  };
  return (
    <form
      className="space-y-2 rounded-xl border border-border p-3"
      onSubmit={(e) => {
        e.preventDefault();
        void submit();
      }}
    >
      <label className="block text-xs text-muted-foreground">
        {t("Name", "Name")}
        <Input
          value={form.name}
          maxLength={80}
          onChange={(e) => setForm({ ...form, name: e.target.value })}
          className="mt-1"
        />
      </label>
      <label className="block text-xs text-muted-foreground">
        {t("When to use it", "Wann er genutzt wird")}
        <Input
          value={form.description}
          maxLength={300}
          placeholder={t(
            "e.g. When I ask for an offer to a customer",
            "z. B. Wenn ich ein Angebot für einen Kunden möchte",
          )}
          onChange={(e) => setForm({ ...form, description: e.target.value })}
          className="mt-1"
        />
      </label>
      <label className="block text-xs text-muted-foreground">
        {t("Instructions", "Anleitung")}
        <Textarea
          value={form.instructions}
          maxLength={20000}
          rows={8}
          placeholder={t(
            "Write the steps your Copilot should follow.",
            "Schreibe die Schritte, denen dein Copilot folgen soll.",
          )}
          onChange={(e) => setForm({ ...form, instructions: e.target.value })}
          className="mt-1"
        />
      </label>
      <div className="flex justify-end gap-2">
        <Button type="button" size="sm" variant="ghost" onClick={onDone}>
          {t("Cancel", "Abbrechen")}
        </Button>
        <Button type="submit" size="sm" disabled={!ready || save.isPending}>
          {t("Save", "Speichern")}
        </Button>
      </div>
    </form>
  );
}

function OwnRow({ skill, onEdit }: { skill: CopilotOwnSkillDTO; onEdit: () => void }) {
  const t = useT();
  const save = useSaveOwnSkill();
  const del = useDeleteOwnSkill();
  return (
    <li className="flex items-start gap-2 rounded-xl bg-muted px-3 py-2">
      <div className="min-w-0 flex-1">
        <div className="truncate text-sm">{skill.name}</div>
        {skill.description && (
          <div className="line-clamp-2 text-xs text-muted-foreground">{skill.description}</div>
        )}
      </div>
      <Button
        size="icon"
        variant="ghost"
        className="h-7 w-7"
        onClick={onEdit}
        aria-label={t(`Edit ${skill.name}`, `${skill.name} bearbeiten`)}
      >
        <Pencil className="h-3.5 w-3.5" aria-hidden />
      </Button>
      <Button
        size="icon"
        variant="ghost"
        className="h-7 w-7"
        disabled={del.isPending}
        onClick={() => {
          if (
            window.confirm(
              t(`Delete your skill "${skill.name}"?`, `Deinen Skill „${skill.name}“ löschen?`),
            )
          )
            del.mutate(skill.id);
        }}
        aria-label={t(`Delete ${skill.name}`, `${skill.name} löschen`)}
      >
        <Trash2 className="h-3.5 w-3.5" aria-hidden />
      </Button>
      <Switch
        checked={skill.enabled}
        disabled={save.isPending}
        onCheckedChange={(enabled) => save.mutate({ id: skill.id, enabled })}
        aria-label={t(`Use ${skill.name} in my Copilot`, `${skill.name} in meinem Copilot nutzen`)}
      />
    </li>
  );
}

export function CopilotSkillsTab() {
  const t = useT();
  const { data } = useMyCopilotSkills();
  // "new", an own skill's id, or nothing open.
  const [editing, setEditing] = useState<string | null>(null);
  if (!data) {
    return <p className="p-3 text-xs text-muted-foreground">{t("Loading…", "Wird geladen…")}</p>;
  }
  const full = data.own.length >= data.maxOwn;
  return (
    <div className="space-y-4 p-3" data-testid="copilot-my-skills">
      <p className="text-xs text-muted-foreground">
        {t(
          "Skills your Copilot uses in your chats. It loads one when your request calls for it.",
          "Skills, die dein Copilot in deinen Chats nutzt. Er lädt einen, wenn deine Anfrage ihn braucht.",
        )}
      </p>

      <section>
        <div className="flex items-center justify-between gap-2">
          <h4 className="text-sm font-medium">{t("Your own", "Deine eigenen")}</h4>
          {editing === null && (
            <Button
              size="sm"
              variant="outline"
              disabled={full}
              onClick={() => setEditing("new")}
              title={
                full
                  ? t(
                      `You can keep up to ${data.maxOwn} skills of your own.`,
                      `Du kannst bis zu ${data.maxOwn} eigene Skills haben.`,
                    )
                  : undefined
              }
            >
              <Plus className="mr-1 h-3.5 w-3.5" aria-hidden />
              {t("New skill", "Neuer Skill")}
            </Button>
          )}
        </div>
        <p className="mt-1 text-xs text-muted-foreground">
          {t(
            "Only you and your Copilot read what you write here.",
            "Was du hier schreibst, lesen nur du und dein Copilot.",
          )}
        </p>
        {editing === "new" && (
          <div className="mt-2">
            <OwnSkillForm skill={null} onDone={() => setEditing(null)} />
          </div>
        )}
        <ul className="mt-1.5 space-y-1.5">
          {data.own.map((skill) =>
            editing === skill.id ? (
              <li key={skill.id} className="py-2">
                <OwnSkillForm skill={skill} onDone={() => setEditing(null)} />
              </li>
            ) : (
              <OwnRow key={skill.id} skill={skill} onEdit={() => setEditing(skill.id)} />
            ),
          )}
        </ul>
        {data.own.length === 0 && editing === null && (
          <p className="mt-2 text-xs text-muted-foreground">
            {t(
              "Nothing yet. Write down how you want a recurring task done.",
              "Noch nichts. Schreib auf, wie eine wiederkehrende Aufgabe erledigt werden soll.",
            )}
          </p>
        )}
      </section>

      {data.organisation.length > 0 && (
        <section>
          <h4 className="text-sm font-medium">
            {t("From your organisation", "Aus deiner Organisation")}
          </h4>
          <ul className="mt-1.5 space-y-1.5">
            {data.organisation.map((skill) => (
              <OrganisationRow key={skill.skillId} skill={skill} />
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}

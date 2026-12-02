// Settings: which of the organisation's skills the Copilot offers
// (GET /settings/copilot/skills, PUT /settings/copilot/skills/{id}). The
// Copilot appears in no agent list, so this is the one place it is given a
// skill. A switch here counts for everybody the Copilot works for.
import { useMemo, useState } from "react";
import { Link } from "@tanstack/react-router";
import { toast } from "sonner";

import { Switch } from "@/components/ui/switch";
import { useMay } from "@/lib/governance-hooks";
import {
  useCopilotSkills,
  useSetCopilotSkill,
  useSetCopilotSkills,
  type CopilotSkillDTO,
} from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** From this many skills on, the list gets a filter. */
const FILTER_FROM = 8;

function Row({ skill, canManage }: { skill: CopilotSkillDTO; canManage: boolean }) {
  const t = useT();
  const set = useSetCopilotSkill();
  const change = async (enabled: boolean) => {
    try {
      await set.mutateAsync({ skillId: skill.skillId, enabled });
    } catch (err) {
      toast.error(
        err instanceof Error
          ? err.message
          : t("Could not change the skill.", "Skill konnte nicht geändert werden."),
      );
    }
  };
  return (
    <li className="flex items-start gap-3 py-2">
      <div className="min-w-0 flex-1">
        <div className="truncate text-sm">{skill.name}</div>
        {skill.description && (
          <div className="line-clamp-2 text-[11px] text-muted-foreground">{skill.description}</div>
        )}
        {skill.systems.length > 0 && (
          <div className="mt-0.5 text-[11px] text-muted-foreground">
            {t(
              `Uses ${skill.systems.join(", ")}: only for a person who may use it.`,
              `Nutzt ${skill.systems.join(", ")}: nur für Personen, die es nutzen dürfen.`,
            )}
          </div>
        )}
        {skill.pinnedSemver && (
          <div className="mt-0.5 text-[11px] text-[color:var(--status-warning)]">
            {t(
              `The Copilot uses version ${skill.pinnedSemver}; ${skill.semver} is published.`,
              `Der Copilot nutzt Version ${skill.pinnedSemver}; ${skill.semver} ist veröffentlicht.`,
            )}{" "}
            {canManage && (
              <button
                type="button"
                onClick={() => change(true)}
                disabled={set.isPending}
                className="underline disabled:opacity-50"
              >
                {t("Update", "Aktualisieren")}
              </button>
            )}
          </div>
        )}
      </div>
      <Switch
        checked={skill.enabled}
        onCheckedChange={change}
        disabled={!canManage || set.isPending}
        aria-label={t(`Offer ${skill.name} in the Copilot`, `${skill.name} im Copilot anbieten`)}
      />
    </li>
  );
}

export function CopilotSkillsSetting() {
  const t = useT();
  const may = useMay();
  const canManage = may("settings:manage");
  const { data: skills } = useCopilotSkills();
  const [query, setQuery] = useState("");
  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return (skills ?? []).filter(
      (s) => !q || s.name.toLowerCase().includes(q) || s.description.toLowerCase().includes(q),
    );
  }, [skills, query]);
  const setAll = useSetCopilotSkills();
  if (!skills) return null;
  const on = skills.filter((s) => s.enabled).length;
  // With a filter, the two buttons act on what is shown.
  const filtered = shown.length !== skills.length;
  const shownOn = shown.filter((s) => s.enabled).length;
  const switchShown = async (enabled: boolean) => {
    try {
      await setAll.mutateAsync(
        filtered ? { enabled, skillIds: shown.map((s) => s.skillId) } : { enabled },
      );
    } catch (err) {
      toast.error(
        err instanceof Error
          ? err.message
          : t("Could not change the skills.", "Skills konnten nicht geändert werden."),
      );
    }
  };
  const BULK =
    "rounded-md border border-border px-2 py-1 text-xs text-muted-foreground transition hover:text-foreground disabled:opacity-40";

  return (
    <div className="mt-5 border-t border-border pt-4" data-testid="copilot-skills">
      <div className="flex items-baseline justify-between gap-2">
        <h4 className="text-sm font-medium">Skills</h4>
        {skills.length > 0 && (
          <span className="text-[11px] text-muted-foreground">
            {t(`${on} of ${skills.length} on`, `${on} von ${skills.length} an`)}
          </span>
        )}
      </div>
      <p className="mt-1 text-[11px] text-muted-foreground">
        {t(
          "The Copilot offers these skills to everyone it works for, and loads one when a request calls for it.",
          "Der Copilot bietet diese Skills allen an, für die er arbeitet, und lädt einen, wenn eine Anfrage ihn braucht.",
        )}
      </p>
      {skills.length === 0 ? (
        <p className="mt-3 text-xs text-muted-foreground">
          {t("Your organisation has no skills yet.", "Deine Organisation hat noch keine Skills.")}{" "}
          <Link to="/skills" className="underline">
            {t("Create one", "Einen anlegen")}
          </Link>
        </p>
      ) : (
        <>
          {skills.length >= FILTER_FROM && (
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={t("Filter skills", "Skills filtern")}
              aria-label={t("Filter skills", "Skills filtern")}
              className="mt-3 w-full rounded-md border border-border bg-background/40 px-2 py-1 text-sm text-foreground"
            />
          )}
          {canManage && shown.length > 0 && (
            <div className="mt-3 flex flex-wrap gap-2">
              <button
                type="button"
                onClick={() => switchShown(true)}
                disabled={setAll.isPending || shownOn === shown.length}
                className={BULK}
              >
                {filtered
                  ? t(`Switch these ${shown.length} on`, `Diese ${shown.length} einschalten`)
                  : t("Switch all on", "Alle einschalten")}
              </button>
              <button
                type="button"
                onClick={() => switchShown(false)}
                disabled={setAll.isPending || shownOn === 0}
                className={BULK}
              >
                {filtered
                  ? t(`Switch these ${shown.length} off`, `Diese ${shown.length} ausschalten`)
                  : t("Switch all off", "Alle ausschalten")}
              </button>
            </div>
          )}
          <ul className="mt-2 max-h-72 divide-y divide-border overflow-y-auto pr-1">
            {shown.map((skill) => (
              <Row key={skill.skillId} skill={skill} canManage={canManage} />
            ))}
          </ul>
          {shown.length === 0 && (
            <p className="mt-2 text-xs text-muted-foreground">
              {t("No skill matches.", "Kein Skill passt.")}
            </p>
          )}
        </>
      )}
    </div>
  );
}

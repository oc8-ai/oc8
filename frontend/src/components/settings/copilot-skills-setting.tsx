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
  useCopilotPersonalSkillOwners,
  useCopilotSettings,
  useCopilotSkills,
  useReleaseCopilotSkill,
  useSetCopilotSkill,
  useSetCopilotSkills,
  useUpdateCopilotSettings,
  type CopilotSkillDTO,
} from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** From this many skills on, the list gets a filter. */
const FILTER_FROM = 8;

function Row({
  skill,
  canManage,
  releasable,
}: {
  skill: CopilotSkillDTO;
  canManage: boolean;
  /** People choose among released skills only: each row says whether it is one. */
  releasable: boolean;
}) {
  const t = useT();
  const set = useSetCopilotSkill();
  const release = useReleaseCopilotSkill();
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
        {releasable && !skill.enabled && (
          <label className="mt-1 flex items-center gap-1.5 text-[11px] text-muted-foreground">
            <input
              type="checkbox"
              checked={!!skill.released}
              disabled={!canManage || release.isPending}
              onChange={(e) =>
                release.mutate(
                  { skillId: skill.skillId, released: e.target.checked },
                  {
                    onError: (err) =>
                      toast.error(
                        err instanceof Error
                          ? err.message
                          : t("Could not change the skill.", "Skill konnte nicht geändert werden."),
                      ),
                  },
                )
              }
            />
            {t(
              "People may switch it on for themselves",
              "Personen dürfen ihn für sich einschalten",
            )}
          </label>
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

/** The skills people wrote for their own Copilot: whose and the name. Their
 *  text is the person's own and is never loaded here. */
function PersonalSkills() {
  const t = useT();
  const { data: rows } = useCopilotPersonalSkillOwners();
  if (!rows || rows.length === 0) return null;
  const people = new Set(rows.map((r) => r.memberId)).size;
  return (
    <details className="mt-4 border-t border-border pt-3" data-testid="copilot-personal-skills">
      <summary className="cursor-pointer text-sm">
        {t(
          `Personal skills: ${rows.length} by ${people} ${people === 1 ? "person" : "people"}`,
          `Persönliche Skills: ${rows.length} von ${people} ${people === 1 ? "Person" : "Personen"}`,
        )}
      </summary>
      <p className="mt-1 text-[11px] text-muted-foreground">
        {t(
          "People write these for their own Copilot. You see the name and whose it is; the text stays with the person.",
          "Personen schreiben diese für ihren eigenen Copilot. Du siehst den Namen und wem er gehört; der Text bleibt bei der Person.",
        )}
      </p>
      <ul className="mt-2 max-h-48 space-y-1 overflow-y-auto text-xs">
        {rows.map((r) => (
          <li key={`${r.memberId}:${r.name}`} className="flex justify-between gap-3">
            <span className="min-w-0 truncate">{r.name}</span>
            <span className="shrink-0 text-muted-foreground">
              {r.memberName}
              {!r.enabled && ` · ${t("off", "aus")}`}
            </span>
          </li>
        ))}
      </ul>
    </details>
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
  const { data: settings } = useCopilotSettings();
  const updateSettings = useUpdateCopilotSettings();
  const choice = settings?.personalSkillChoice ?? "released";
  const setChoice = async (personalSkillChoice: "released" | "all") => {
    if (!settings) return;
    try {
      await updateSettings.mutateAsync({
        maxActiveFollowups: settings.maxActiveFollowups,
        personalSkillChoice,
      });
    } catch (err) {
      toast.error(
        err instanceof Error
          ? err.message
          : t(
              "Could not update the Copilot settings.",
              "Copilot-Einstellungen konnten nicht aktualisiert werden.",
            ),
      );
    }
  };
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
              <Row
                key={skill.skillId}
                skill={skill}
                canManage={canManage}
                releasable={choice === "released"}
              />
            ))}
          </ul>
          {shown.length === 0 && (
            <p className="mt-2 text-xs text-muted-foreground">
              {t("No skill matches.", "Kein Skill passt.")}
            </p>
          )}
        </>
      )}
      {skills.length > 0 && (
        <label className="mt-4 block border-t border-border pt-3 text-xs text-muted-foreground">
          {t(
            "Skills people may switch on for their own Copilot",
            "Skills, die Personen für ihren eigenen Copilot einschalten dürfen",
          )}
          <select
            value={choice}
            disabled={!canManage || !settings || updateSettings.isPending}
            onChange={(e) => setChoice(e.target.value as "released" | "all")}
            className="mt-1 block w-full rounded-md border border-border bg-background/40 px-2 py-1 text-sm text-foreground"
          >
            <option value="released">
              {t("Only the ones I release", "Nur die, die ich freigebe")}
            </option>
            <option value="all">{t("All skills", "Alle Skills")}</option>
          </select>
          <span className="mt-1 block text-[11px]">
            {choice === "all"
              ? t(
                  "Everyone can see every skill's name and read its instructions through their Copilot.",
                  "Alle sehen den Namen jedes Skills und können seine Anleitung über ihren Copilot lesen.",
                )
              : t(
                  "Tick a skill above to release it. The others stay unnamed for people.",
                  "Hake oben einen Skill an, um ihn freizugeben. Die anderen bleiben für Personen ungenannt.",
                )}
          </span>
        </label>
      )}
      <PersonalSkills />
    </div>
  );
}

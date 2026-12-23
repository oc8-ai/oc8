// How an agent's releases and dates read, for the review list, its question
// and the agent page.
import {
  areaList,
  type AgentDataRights,
  type AgentRelease,
  type Named,
} from "@/lib/data-rights-api";
import { useDepartments } from "@/lib/hooks";
import { useLang, useT } from "@/lib/i18n";
import { useOrgTimezone } from "@/lib/timezones";

/** The organisation's live team departments, as far as they have arrived. */
export function useTeams(): Named[] {
  const { data: page } = useDepartments({ pageSize: 200 });
  return (page?.items ?? [])
    .filter((one) => (one.kind ?? "standard") === "standard" && !one.deletedAt)
    .map(({ id, name }) => ({ id, name }));
}

export function useReleaseTexts(teams: Named[]) {
  const t = useT();
  const { lang } = useLang();
  const timeZone = useOrgTimezone();
  return {
    until: (iso: string) =>
      new Date(iso).toLocaleDateString(lang === "de" ? "de-DE" : "en-GB", {
        day: "2-digit",
        month: lang === "de" ? "2-digit" : "short",
        year: "numeric",
        timeZone,
      }),
    /** Which areas, and who gets them; null: nothing is released. */
    released: (agent: AgentDataRights, release: AgentRelease) => {
      if (release.areas.length === 0) return null;
      const named = [...agent.departments, ...teams];
      const who = release.departmentIds.map(
        (id) =>
          named.find((one) => one.id === id)?.name ??
          t("another department", "eine andere Abteilung"),
      );
      if (release.conversations) who.push(t("people from outside", "Personen von außen"));
      return { areas: areaList(release.areas, t), who: who.join(", ") };
    },
  };
}

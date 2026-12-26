// Whom releases show a thing to, for who manages them.
import { useEffect, useRef, useState } from "react";

import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { fill } from "@/components/connections/texts";
import { useMay } from "@/lib/governance-hooks";
import { useT } from "@/lib/i18n";
import { useWorldReaders, type WorldReaders } from "@/lib/world-map-api";
import { BUTTON, Note, Section } from "./thing-parts";
import { heldUpText } from "./world-texts";

export function ReadersSection({ refId }: { refId: string }) {
  const t = useT();
  const may = useMay();
  const [asked, setAsked] = useState(false);
  const query = useWorldReaders(refId, asked);
  // The button that had the focus gives way to the section.
  const place = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (asked) place.current?.focus({ preventScroll: true });
  }, [asked]);
  if (!may("world:manage") && !may("department:manage")) return null;
  const title = t("Who sees this?", "Wer sieht das?");
  if (!asked) {
    return (
      <button type="button" onClick={() => setAsked(true)} className={BUTTON}>
        {title}
      </button>
    );
  }
  return (
    <div ref={place} tabIndex={-1} className="w-full">
      <Section title={title}>
        {query.data ? (
          <>
            {query.data.records.map((one) => (
              <Readers key={one.record.refId} of={one} named={query.data.records.length > 1} />
            ))}
            <Note>
              {t(
                "People with their own login to the system may see it too.",
                "Wer einen eigenen Zugang zum System hat, sieht es vielleicht auch.",
              )}
            </Note>
          </>
        ) : query.isError && !query.isFetching ? (
          <LoadFailed onRetry={() => void query.refetch()} />
        ) : (
          <LoadingLine text={heldUpText(query, t) ?? undefined} />
        )}
      </Section>
    </div>
  );
}

function Readers({ of, named }: { of: WorldReaders["records"][number]; named: boolean }) {
  const t = useT();
  const { record, departments, agents } = of;
  return (
    <div className="space-y-2 text-sm [overflow-wrap:anywhere]">
      {named && (
        <p className="font-medium">
          {record.name} <span className="text-xs text-muted-foreground">{record.system}</span>
        </p>
      )}
      {departments.length === 0 && agents.length === 0 && (
        <p>{t("No department and no agent.", "Keine Abteilung und kein Agent.")}</p>
      )}
      {departments.length > 0 && (
        <div>
          <Note>{t("Departments", "Abteilungen")}</Note>
          <ul>
            {departments.map((one) => (
              <li key={one.id}>{one.name}</li>
            ))}
          </ul>
        </div>
      )}
      {agents.length > 0 && (
        <div>
          <Note>{t("Agents", "Agenten")}</Note>
          <ul>
            {agents.map((agent) => {
              const to = agent.departments.map((one) => one.name);
              if (agent.outside) to.push(t("people outside", "Leute von außen"));
              return (
                <li key={agent.id}>
                  {to.length > 0
                    ? fill(
                        t(
                          "{agent}, may pass it on to: {people}",
                          "{agent}, darf es weitergeben an: {people}",
                        ),
                        {
                          agent: agent.name,
                          people: to.join(", "),
                        },
                      )
                    : agent.name}
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </div>
  );
}

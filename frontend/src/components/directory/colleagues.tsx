// What everybody sees: name, department and job title. Nothing leads on from here, and
// nothing says who uses oc8.
import { useState } from "react";

import { Panel } from "@/components/app-shell";
import { useFocusAfterMore } from "@/components/world/load-more";
import { Outside } from "@/components/world/own-outside";
import { useColleagues } from "@/lib/directory-api";
import { useT } from "@/lib/i18n";
import { PagedList } from "./paged-list";

export function Colleagues() {
  const t = useT();
  const [word, setWord] = useState<string | undefined>();
  const query = useColleagues(word);
  const focus = useFocusAfterMore<HTMLUListElement>();
  return (
    <Panel className="p-4">
      <PagedList
        word={word}
        onWord={setWord}
        label={t("Search colleagues", "Kollegen suchen")}
        query={query}
        empty={t("Nobody is listed yet.", "Hier steht noch niemand.")}
        focus={focus}
      >
        {query.items?.map(({ id, name, department, jobTitle }) => (
          <li
            key={id}
            className="grid gap-x-4 py-2.5 [overflow-wrap:anywhere] sm:grid-cols-3 sm:items-baseline"
          >
            <span className="min-w-0 text-sm font-medium">
              <Outside>{name}</Outside>
            </span>
            <About
              label={t("Department:", "Abteilung:")}
              text={department}
              column="sm:col-start-2"
            />
            <About label={t("Job title:", "Position:")} text={jobTitle} column="sm:col-start-3" />
          </li>
        ))}
      </PagedList>
    </Panel>
  );
}

function About({ label, text, column }: { label: string; text: string | null; column: string }) {
  if (!text) return null;
  return (
    <span className={`min-w-0 text-xs text-muted-foreground sm:text-sm ${column}`}>
      <span className="sr-only"> {label} </span>
      <Outside>{text}</Outside>
    </span>
  );
}

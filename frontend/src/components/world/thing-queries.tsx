// Questions a system answers live about a thing. An answer is asked for on
// every click and kept nowhere.
import { useEffect } from "react";

import { LoadFailed } from "@/components/data-rights/states";
import { fill } from "@/components/connections/texts";
import { ApiError } from "@/lib/api";
import { refusalCode } from "@/lib/data-rights-api";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import {
  useAskWorldQuery,
  useWorldQueries,
  type WorldAnswer,
  type WorldThing,
} from "@/lib/world-map-api";
import { BUTTON, Note, Section } from "./thing-parts";
import {
  formatCount,
  formatTime,
  nothingText,
  problemText,
  silentText,
  valueText,
} from "./world-texts";

/** An answer belongs to the records it was asked about: it goes as soon as the
 *  thing is read anew (`isReading`), as that may be made of others then. The
 *  caller's key does the same for other records. */
export function QueriesSection({ thing, isReading }: { thing: WorldThing; isReading: boolean }) {
  const t = useT();
  const { lang } = useLang();
  const offered = useWorldQueries(thing.refId);
  const ask = useAskWorldQuery(thing.refId);
  const { reset } = ask;
  useEffect(() => {
    // One still to come is not taken any more either.
    if (isReading) reset();
  }, [isReading, reset]);
  const isBusy = ask.isPending || isReading;
  const title = t("Ask the system live", "Live im System nachsehen");

  if (!offered.data) {
    // Nothing to see is nothing to ask; the page itself says so.
    if (!offered.isError || refusalCode(offered.error) === "nothing_to_see") return null;
    return (
      <Section title={title}>
        <LoadFailed onRetry={() => void offered.refetch()} />
      </Section>
    );
  }
  if (offered.data.queries.length === 0) return null;
  return (
    <Section title={title}>
      <div className="flex flex-wrap gap-2">
        {offered.data.queries.map((query) => (
          <button
            key={query.key}
            type="button"
            // Not `disabled`: that would take the focus away.
            aria-disabled={isBusy}
            aria-pressed={ask.variables === query.key}
            onClick={() => !isBusy && ask.mutate(query.key)}
            className={BUTTON}
          >
            {resolveTranslation(query.label, query.labelTranslations, lang)}
          </button>
        ))}
      </div>
      {ask.isError && (
        <p role="alert" className="text-sm">
          <Refused error={ask.error} />
        </p>
      )}
      <Answer
        answer={isReading ? undefined : ask.data}
        at={ask.submittedAt}
        thing={thing}
        isPending={ask.isPending}
      />
    </Section>
  );
}

function Refused({ error }: { error: unknown }) {
  const t = useT();
  if (error instanceof ApiError && error.status === 429) {
    return fill(
      t(
        "Too many questions right now. Try again in {seconds} seconds.",
        "Gerade sind es zu viele Fragen. Versuch es in {seconds} Sekunden noch einmal.",
      ),
      { seconds: String(Math.max(error.retryAfter ?? 60, 1)) },
    );
  }
  return refusalCode(error) === "nothing_to_see" ? nothingText(t) : problemText(null, t);
}

/** What there is to say about the answer stands in a place that is always there:
 *  a screen reader announces only what changes in one it knows. */
function Answer({
  answer,
  at,
  thing,
  isPending,
}: {
  answer: WorldAnswer | undefined;
  at: number;
  thing: WorldThing;
  isPending: boolean;
}) {
  const t = useT();
  const { lang } = useLang();
  const system = answer?.system ?? "";
  const shown = answer?.problem === null ? answer.records.length : null;
  const asked = fill(t("Asked in {system} at {time}", "In {system} gefragt um {time}"), {
    system,
    time: formatTime(at, lang),
  });
  const notes: string[] = [];
  if (answer && shown !== null) {
    if (answer.more) {
      notes.push(
        fill(t("There may be more in {system}.", "In {system} kann es noch mehr geben."), {
          system,
        }),
      );
    }
    if (answer.capped) {
      notes.push(
        t(
          "Not all addresses and people were asked about.",
          "Es wurde nicht nach allen Adressen und Personen gefragt.",
        ),
      );
    }
    if (answer.silent.length > 0) notes.push(silentText(answer.silent, t));
  }
  return (
    <>
      {answer && shown !== null && shown > 0 && (
        <Records answer={answer} caption={asked} thing={thing} />
      )}
      <div role="status" className="space-y-2">
        {isPending && <Note>{t("Asking the system…", "Das System wird gefragt…")}</Note>}
        {answer && answer.problem !== null && (
          <p className="text-sm">{problemText(answer.problem, t, { system })}</p>
        )}
        {shown === 0 && (
          <>
            <p className="text-sm">{nothingText(t)}</p>
            <Note>{asked}</Note>
          </>
        )}
        {shown !== null && shown > 0 && (
          <p className="sr-only">
            {fill(t("{n} shown", "{n} angezeigt"), { n: formatCount(shown, lang) })}
          </p>
        )}
        {notes.length > 0 && <Note>{notes.join(" ")}</Note>}
      </div>
    </>
  );
}

function Records({
  answer,
  caption,
  thing,
}: {
  answer: WorldAnswer;
  caption: string;
  thing: WorldThing;
}) {
  const t = useT();
  const { lang } = useLang();
  const { records } = answer;
  // Only a record of the same kind and system calls a field the same.
  const facts = thing.records
    .filter((record) => record.kind === answer.kind && record.system === answer.system)
    .flatMap((record) => record.facts);
  const columns = [...new Set(records.flatMap((record) => Object.keys(record)))]
    .filter((key) => key !== "id")
    .map((key) => {
      const fact = facts.find((one) => one.key === key);
      return {
        key,
        label: fact
          ? resolveTranslation(fact.label, fact.labelTranslations, lang)
          : key.replace(/_id$/, "").replaceAll("_", " "),
      };
    });
  return (
    <div className="overflow-x-auto" tabIndex={0} role="group" aria-label={caption}>
      <table className="w-full text-left text-xs">
        <caption className="caption-top pb-2 text-left text-muted-foreground">{caption}</caption>
        <thead>
          <tr className="border-b border-border text-muted-foreground">
            {columns.map(({ key, label }) => (
              <th key={key} scope="col" className="whitespace-nowrap py-1.5 pr-4 font-medium">
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {records.map((record, at) => (
            <tr key={at} className="border-b border-border/60 last:border-none">
              {columns.map(({ key }) => (
                <td key={key} className="max-w-72 py-1.5 pr-4 align-top [overflow-wrap:break-word]">
                  {/* Systems say false for an empty field, too, and which it is, is not known. */}
                  {(record[key] === false ? null : valueText(record[key], t, lang)) ?? "–"}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

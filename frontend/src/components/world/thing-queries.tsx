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
import { BUTTON, Note, Section, SystemLink } from "./thing-parts";
import {
  factText,
  formatCount,
  formatTime,
  nothingText,
  problemText,
  silentText,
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
  isPending,
}: {
  answer: WorldAnswer | undefined;
  at: number;
  isPending: boolean;
}) {
  const t = useT();
  const { lang } = useLang();
  const system = answer?.system ?? "";
  const shown = answer?.problem === null ? answer.rows.length : null;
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
      {answer && shown !== null && shown > 0 && <Rows answer={answer} caption={asked} />}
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

function Rows({ answer, caption }: { answer: WorldAnswer; caption: string }) {
  const t = useT();
  const { lang } = useLang();
  const { system, columns, rows } = answer;
  // Only where one of them leads somewhere.
  const hasLinks = rows.some(({ url }) => url !== null);
  const cell = "max-w-72 py-1.5 pr-4 align-top [overflow-wrap:break-word]";
  return (
    // `relative`: what is only for screen readers would else widen the page.
    <div className="relative overflow-x-auto" tabIndex={0} role="group" aria-label={caption}>
      <table className="w-full text-left text-xs">
        <caption className="caption-top pb-2 text-left text-muted-foreground">{caption}</caption>
        <thead>
          <tr className="border-b border-border text-muted-foreground">
            {columns.map(({ key, label, labelTranslations }) => (
              <th key={key} scope="col" className="whitespace-nowrap py-1.5 pr-4 font-medium">
                {label === key && Object.keys(labelTranslations).length === 0
                  ? key.replace(/_id$/, "").replaceAll("_", " ")
                  : resolveTranslation(label, labelTranslations, lang)}
              </th>
            ))}
            {hasLinks && (
              <th scope="col">
                <span className="sr-only">{t("In the system", "Im System")}</span>
              </th>
            )}
          </tr>
        </thead>
        <tbody>
          {rows.map(({ record, url, cells }) => (
            <tr key={record} className="border-b border-border/60 last:border-none">
              {columns.map(({ key, type }, n) => (
                <td key={key} className={cell}>
                  {factText({ type, ...cells[n] }, t, lang) ?? "–"}
                </td>
              ))}
              {hasLinks && (
                <td className={cell}>
                  <div className="min-w-32">
                    <SystemLink card={{ system, record, url }} exact />
                  </div>
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

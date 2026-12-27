// The numbers an answer cites its sources by, outside of its text: in what the
// components it rendered say. `ChatMarkdown` reads the same sources there.

import { createContext, useContext, type ReactNode } from "react";

import { citations } from "@/components/citations";
import type { ChatSourceDTO } from "@/lib/hooks-chat";
import { useT } from "@/lib/i18n";

export interface AnswerSources {
  sources: ChatSourceDTO[];
  onCitation?: (n: number) => void;
}

/** The sources of the answer around; none outside of one. */
export const CitedSources = createContext<AnswerSources>({ sources: [] });

/** The number of a source, leading to it. */
export function CitationMark({ n, sources, onCitation }: AnswerSources & { n: number }) {
  const t = useT();
  const title = sources.find((s) => s.n === n)?.title ?? "";
  return (
    <sup>
      <button
        type="button"
        onClick={() => onCitation?.(n)}
        aria-label={t(`Source ${n}: ${title}`, `Quelle ${n}: ${title}`)}
        className="rounded-md px-0.5 font-mono text-xs text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
      >
        [{n}]
      </button>
    </sup>
  );
}

function marksIn(text: string, sources: ChatSourceDTO[]) {
  return sources.length === 0
    ? []
    : citations(text).filter(({ n }) => sources.some((s) => s.n === n));
}

const endOf = (text: string, at: number) => text.indexOf("]", at) + 1;

/** `text` without its marks, to compare or to format by. */
export function uncited(text: string, sources: ChatSourceDTO[]): string {
  return marksIn(text, sources).reduceRight(
    (rest, { at }) => rest.slice(0, at) + rest.slice(endOf(rest, at)),
    text,
  );
}

/** Plain text with a mark for each number that cites. `show` formats what is between. */
export function Cited({
  text,
  show = (part) => part,
}: {
  text: string;
  show?: (part: string) => string;
}) {
  const of = useContext(CitedSources);
  const out: ReactNode[] = [];
  let end = 0;
  for (const { at, n } of marksIn(text, of.sources)) {
    out.push(show(text.slice(end, at)), <CitationMark key={at} n={n} {...of} />);
    end = endOf(text, at);
  }
  return (
    <>
      {out}
      {show(text.slice(end))}
    </>
  );
}

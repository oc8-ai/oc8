// The numbers an answer cites its sources by, outside of its text: in what the
// components it rendered say. `ChatMarkdown` reads the same sources there.

import { createContext, useContext, type ReactNode } from "react";

import { citations, codeIn } from "@/components/citations";
import type { ChatSourceDTO } from "@/lib/hooks-chat";
import { useT } from "@/lib/i18n";
import { isWebAddress } from "@/lib/web-address";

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

type Piece = { at: number; end: number } & (
  | { n: number }
  | { words: string; source: ChatSourceDTO | undefined }
);

// `[text](address)`, also with one pair of brackets in the text or two in the address.
const LINK =
  /(?<!\\)\[((?:\\.|[^[\]\\]|\[(?:\\.|[^[\]\\])*\])+)\]\(\s*(?:<([^<>\n]*)>|((?:\\.|[^\s()\\]|\((?:[^\s()]|\([^\s()]*\))*\))+))(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)/g;
/** Else it is a remark in brackets, which must not vanish. */
const ADDRESS =
  /^(?:[a-z][a-z0-9+.-]*:\/\/|(?:https?|mailto|tel|javascript|data):|\.{0,2}\/|#|www\.)/i;

function sameAddress(one: unknown, other: string): boolean {
  if (!isWebAddress(one) || !isWebAddress(other)) return false;
  return new URL(one).href === new URL(other).href;
}

/** What of `text` is not shown as written: links, and marks of `sources`. */
function piecesOf(text: string, sources: ChatSourceDTO[]): Piece[] {
  const code = text.includes("](") ? codeIn(text) : [];
  const links = [...text.matchAll(LINK)].flatMap((m): Piece[] => {
    const address = m[2] ?? m[3];
    if (!ADDRESS.test(address) || code.some(([a, b]) => a <= m.index && m.index < b)) return [];
    return [
      {
        at: m.index,
        end: m.index + m[0].length,
        words: m[1].replace(/\\([[\]()\\])/g, "$1"),
        source: sources.find((s) => sameAddress(s.url, address)),
      },
    ];
  });
  const marks = sources.length === 0 ? [] : citations(text);
  return [
    ...links,
    ...marks
      .filter(
        ({ at, n }) =>
          sources.some((s) => s.n === n) && !links.some((l) => l.at <= at && at < l.end),
      )
      .map(({ at, n }) => ({ at, end: text.indexOf("]", at) + 1, n })),
  ].sort((a, b) => a.at - b.at);
}

/** `text` as words alone, to compare, to format by, or where no link can stand: links are
 *  their text, and the marks of `sources` are left out. */
export function inWords(text: string, sources: ChatSourceDTO[] = []): string {
  return piecesOf(text, sources).reduceRight(
    (rest, piece) =>
      rest.slice(0, piece.at) + ("n" in piece ? "" : piece.words) + rest.slice(piece.end),
    text,
  );
}

/** Text of a component, with a mark for each number that cites. A link the model wrote is
 *  its text: nobody has checked where it goes, unless that is a source of this answer.
 *  `show` formats what is between the marks. */
export function Cited({
  text,
  show = (part) => part,
}: {
  text: string;
  show?: (part: string) => string;
}) {
  const t = useT();
  const of = useContext(CitedSources);
  const out: ReactNode[] = [];
  let end = 0;
  for (const piece of piecesOf(text, of.sources)) {
    out.push(show(text.slice(end, piece.at)));
    end = piece.end;
    if ("n" in piece) out.push(<CitationMark key={piece.at} n={piece.n} {...of} />);
    else if (!piece.source) out.push(show(piece.words));
    else
      out.push(
        <a
          key={piece.at}
          href={String(piece.source.url)}
          target="_blank"
          rel="noopener noreferrer"
          // Not in the text, or it would be copied along.
          aria-label={`${piece.words} ${t("(opens in a new tab)", "(öffnet in neuem Tab)")}`}
          className="rounded-md text-primary underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
        >
          {show(piece.words)}
        </a>,
      );
  }
  return (
    <>
      {out}
      {show(text.slice(end))}
    </>
  );
}

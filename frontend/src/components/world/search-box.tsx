import { useEffect, useRef, useState } from "react";
import { Search } from "lucide-react";

import { useT } from "@/lib/i18n";
import { useDebouncedValue } from "@/lib/use-debounced-value";
import { LONGEST_WORD, TYPING_MS, wordOf } from "./overview-search";

/** Tells of the word once typing has stopped, or at once on Enter. */
export function SearchBox({
  word,
  onWord,
  label,
  placeholder,
}: {
  word: string | undefined;
  onWord: (word: string | undefined) => void;
  /** Without them it searches the company overview. */
  label?: string;
  placeholder?: string;
}) {
  const t = useT();
  const [typed, setTyped] = useState(word ?? "");
  const settled = useDebouncedValue(typed, TYPING_MS);
  // What this box last put into the address. Anything else there came from
  // outside (the menu, a step back) and belongs into the box.
  const sent = useRef(word);

  const send = (text: string) => {
    const next = wordOf(text);
    if (next === sent.current) return;
    sent.current = next;
    onWord(next);
  };
  useEffect(() => {
    send(settled);
    // Only when typing has stopped.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settled]);
  useEffect(() => {
    if (word === sent.current) return;
    sent.current = word;
    setTyped(word ?? "");
  }, [word]);

  return (
    <form
      role="search"
      className="relative"
      onSubmit={(event) => {
        event.preventDefault();
        send(typed);
      }}
    >
      <Search
        className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground"
        aria-hidden
      />
      <input
        type="search"
        enterKeyHint="search"
        autoComplete="off"
        maxLength={LONGEST_WORD}
        value={typed}
        onChange={(event) => setTyped(event.target.value)}
        aria-label={label ?? t("Search the company overview", "In der Firmenübersicht suchen")}
        placeholder={placeholder ?? t("Name, email or VAT number", "Name, E-Mail oder USt-IdNr.")}
        className="w-full rounded-md border border-border bg-background/40 py-2 pl-9 pr-3 text-sm"
      />
    </form>
  );
}

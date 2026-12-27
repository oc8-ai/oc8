// Words that somebody outside wrote: a subject, a place, a name, an address.
import { useState } from "react";

import { plainText, shortMail, wholeMail } from "./own-texts";

/** Such a text can hold signs that turn the direction of what follows. They are taken
 *  out; what runs from right to left by itself keeps to its own place. */
export function Outside({ children }: { children: string }) {
  return <bdi>{plainText(children)}</bdi>;
}

/** Whose it really is. A long one is short until it is looked at; a screen reader always
 *  has the whole. */
export function MailAddress({ children }: { children: string }) {
  const [whole, setWhole] = useState(false);
  const [full, short] = [wholeMail(children), shortMail(children)];
  if (short === full) return <Outside>{full}</Outside>;
  return (
    <button
      type="button"
      aria-label={full}
      onFocus={() => setWhole(true)}
      onBlur={() => setWhole(false)}
      onMouseEnter={() => setWhole(true)}
      onMouseLeave={() => setWhole(false)}
      // Not every phone gives a button the focus.
      onClick={() => setWhole(true)}
      className="inline cursor-text text-left [overflow-wrap:anywhere]"
    >
      <Outside>{whole ? full : short}</Outside>
    </button>
  );
}

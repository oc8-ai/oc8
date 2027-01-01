/** The title a note was given; undefined for one that goes by its first line, which the
 *  server sends as its title too, cut with "…" when it is long. */
export function givenTitle(
  note: { title?: string | null; content: string } | undefined,
): string | undefined {
  if (!note?.title) return undefined;
  const first = note.content
    .split("\n")
    .map((line) => line.split(/\s+/).filter(Boolean).join(" "))
    .find(Boolean);
  const derived =
    first === note.title ||
    (note.title.endsWith("…") && first?.startsWith(note.title.slice(0, -1)));
  return derived ? undefined : note.title;
}

/** How a page calls the webhooks of one agent or flow: by their names, with a
 *  number only where a name is missing or not the only one. Counted in the
 *  order they were made (their ids are UUIDv7), whatever order they came in,
 *  so that a label never moves to another webhook when one is saved. */
export function webhookLabels<W extends { id: string; name?: string | null }>(
  webhooks: readonly W[],
): { webhook: W; label: string }[] {
  const ordered = [...webhooks].sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  const nameOf = (one: W) => one.name?.trim() || "Webhook";
  const names = ordered.map(nameOf);
  // Also what people called them: "Shop 2" may be a name of its own.
  const taken = new Set(names);
  return ordered.map((webhook) => {
    const name = nameOf(webhook);
    if (names.filter((one) => one === name).length === 1) return { webhook, label: name };
    let n = 1;
    while (taken.has(`${name} ${n}`)) n += 1;
    taken.add(`${name} ${n}`);
    return { webhook, label: `${name} ${n}` };
  });
}

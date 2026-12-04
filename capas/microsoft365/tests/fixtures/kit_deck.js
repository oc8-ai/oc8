const { createDeck } = require("/skills/pptx/scripts/deck_kit.js");
(async () => {
  const deck = createDeck({ title: "Kit check", footer: "Kit check" });
  deck.title({ title: "A deck from the design kit", subtitle: "Every slide type once", meta: "Test" });
  deck.agenda({ items: ["One", "Two", "Three", "Four", "Five"] });
  deck.section({ number: "01", title: "Section", subtitle: "A divider" });
  deck.points({ title: "Points", points: [{ title: "First", text: "Some text" }, "A plain point"], takeaway: { value: "42%", label: "a big number" } });
  deck.stats({ title: "Stats", stats: [{ value: "3", label: "Three" }, { value: "25 MB", label: "Size", detail: "per file" }] });
  deck.cards({ title: "Cards", cards: [{ title: "A", text: "Alpha" }, { title: "B", text: "Beta" }, { title: "C", text: "Gamma" }] });
  deck.cards({ title: "Grid", grid: true, cards: [{ title: "A", text: "1" }, { title: "B", text: "2" }, { title: "C", text: "3" }, { title: "D", text: "4" }] });
  deck.compare({ title: "Compare", left: { title: "Before", points: ["Slow"] }, right: { title: "After", points: ["Fast"] }, highlight: "right" });
  deck.process({ title: "Process", steps: [{ title: "Fetch" }, { title: "Edit" }, { title: "Check" }] });
  deck.chart({ title: "Chart", type: "column", labels: ["A", "B"], series: [{ name: "S", values: [1, 2] }], takeaway: "B wins" });
  deck.table({ title: "Table", header: ["Name", "Value"], rows: [["Long cell text that wraps a little", "1"], ["x", "2"]], align: ["l", "r"] });
  deck.quote({ quote: "A quote that fits", author: "Someone" });
  deck.closing({ title: "Next steps", steps: ["Do it"] });
  await deck.save("/workspace/tmp/kit.pptx");
})().catch((e) => { console.error(e.message); process.exit(1); });

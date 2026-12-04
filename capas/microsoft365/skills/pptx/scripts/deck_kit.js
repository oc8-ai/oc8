// deck_kit.js — a finished slide design for new decks. You give content; the kit does
// the layout, typography, color and spacing, so every slide is aligned to one grid and
// the deck looks designed rather than generated.
//
//   const { createDeck } = require("/skills/pptx/scripts/deck_kit.js");
//   const deck = createDeck({ title: "Q1 review", theme: { primary: "286BFF" }, logo: "/workspace/input/logo.png" });
//   deck.title({ title: "Q1 review", subtitle: "Results and next steps", meta: "April 2027" });
//   deck.stats({ title: "Q1 in numbers", stats: [{ value: "€2.4M", label: "Revenue", detail: "+18% vs. Q4" }] });
//   await deck.save("/workspace/output/q1-review.pptx");   // writes, applies the theme, packs
//
// Every slide method takes one object and throws a short, specific error when content does
// not fit its slot (too many items, text too long). Fix the content, not the layout: shorten,
// split across two slides, or pick another slide type. Run `node deck_kit.js --help` for the
// full list of slide types and their limits.
"use strict";
const path = require("path");
const fs = require("fs");
const PptxGenJS = require("pptxgenjs");
const { applyTheme } = require(path.join(__dirname, "apply_theme.js"));

// ---------------------------------------------------------------- canvas and grid
const W = 13.333; // LAYOUT_WIDE
const H = 7.5;
const M = 0.65; // outer margin
const CW = W - 2 * M; // content width
const TITLE_Y = 0.55;
const TITLE_H = 0.8;
const BODY_Y = 1.75; // first content row under a title
const BODY_B = H - 0.85; // content must end above the footer
const GAP = 0.3;

// ---------------------------------------------------------------- theme
const DEFAULT_THEME = {
	name: "Deck",
	primary: "286BFF", // main accent: icons, numbers, chart series 1
	secondary: "20D4BF",
	tertiary: "FF9A3C",
	quaternary: "7A4DFF",
	dark: "0B1020", // dark slides, titles
	text: "1F2937", // body text on light slides
	muted: "6B7280", // captions, footers, secondary text
	surface: "F3F5F9", // card and panel fill on light slides
	line: "E2E6EE", // hairlines, table rules
	background: "FFFFFF",
	headFont: "Arial",
	bodyFont: "Arial",
};

const HEX = /^[0-9A-Fa-f]{6}$/;

function normTheme(t = {}) {
	const theme = { ...DEFAULT_THEME, ...t };
	for (const [k, v] of Object.entries(theme)) {
		if (k.endsWith("Font") || k === "name") continue;
		const hex = String(v).replace(/^#/, "");
		if (!HEX.test(hex)) throw new Error(`theme.${k}: "${v}" is not a 6-digit hex color`);
		theme[k] = hex.toUpperCase();
	}
	return theme;
}

function schemeOf(t) {
	return {
		name: t.name,
		colors: {
			dk1: t.text, lt1: t.background, dk2: t.dark, lt2: t.surface,
			accent1: t.primary, accent2: t.secondary, accent3: t.tertiary, accent4: t.quaternary,
			accent5: t.muted, accent6: t.dark, hlink: t.primary, folHlink: t.muted,
		},
	};
}

// Mix a hex color with white (amount 0..1 of white) — for tints that stay on-brand.
function tint(hex, amount) {
	const n = parseInt(hex, 16);
	const ch = [(n >> 16) & 255, (n >> 8) & 255, n & 255].map((c) => Math.round(c + (255 - c) * amount));
	return ch.map((c) => c.toString(16).padStart(2, "0")).join("").toUpperCase();
}

// Relative luminance, to pick readable text on a filled shape.
function isDark(hex) {
	const n = parseInt(hex, 16);
	const [r, g, b] = [(n >> 16) & 255, (n >> 8) & 255, n & 255].map((c) => {
		const s = c / 255;
		return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
	});
	return 0.2126 * r + 0.7152 * g + 0.0722 * b < 0.45;
}

// ---------------------------------------------------------------- content guards
function need(cond, msg) {
	if (!cond) throw new Error(msg);
}
function str(v, field, max, { optional = false } = {}) {
	if (v === undefined || v === null || v === "") {
		need(optional, `${field} is required`);
		return "";
	}
	const s = String(v);
	need(s.length <= max, `${field} has ${s.length} characters; at most ${max} fit. Shorten it or split the slide.`);
	return s;
}
function list(v, field, min, max) {
	need(Array.isArray(v), `${field} must be an array`);
	need(v.length >= min && v.length <= max, `${field} has ${v.length} items; this slide takes ${min}–${max}. Split it or pick another slide type.`);
	return v;
}

// ---------------------------------------------------------------- the deck
function createDeck(opts = {}) {
	const theme = normTheme({ ...(opts.theme || {}), name: (opts.theme && opts.theme.name) || opts.title || "Deck" });
	const pres = new PptxGenJS();
	pres.layout = "LAYOUT_WIDE";
	pres.theme = { headFontFace: theme.headFont, bodyFontFace: theme.bodyFont };
	if (opts.title) pres.title = String(opts.title);
	if (opts.author) pres.author = String(opts.author);
	if (opts.company) pres.company = String(opts.company).replace(/&(?!amp;)/g, "&amp;");

	const footerText = str(opts.footer ?? opts.title ?? "", "footer", 80, { optional: true });
	let logo = null;
	if (opts.logo) {
		need(fs.existsSync(opts.logo), `logo ${opts.logo} does not exist`);
		const ratio = opts.logoAspect || imageAspect(opts.logo) || 2.5;
		logo = { path: opts.logo, ratio };
	}
	const logoOnDark = opts.logoOnDark && fs.existsSync(opts.logoOnDark) ? { path: opts.logoOnDark, ratio: opts.logoAspect || imageAspect(opts.logoOnDark) || 2.5 } : null;
	let page = 0;
	const T = theme;
	const F = { head: T.headFont, body: T.bodyFont };

	// ---- primitives (fresh option objects every call: pptxgenjs mutates them)
	const shadow = () => ({ type: "outer", color: "000000", blur: 8, offset: 2, angle: 90, opacity: 0.08 });

	function text(slide, value, o) {
		slide.addText(value, {
			isTextBox: true, margin: 0, fontFace: F.body, color: T.text, valign: "top", fit: "none",
			...o,
		});
	}
	function card(slide, x, y, w, h, fill = T.surface, withShadow = false) {
		slide.addShape(pres.shapes.ROUNDED_RECTANGLE, {
			x, y, w, h, rectRadius: 0.12, fill: { color: fill }, line: { color: fill, width: 0 },
			...(withShadow ? { shadow: shadow() } : {}),
		});
	}
	function circle(slide, x, y, d, fill) {
		slide.addShape(pres.shapes.OVAL, { x, y, w: d, h: d, fill: { color: fill }, line: { color: fill, width: 0 } });
	}
	function badge(slide, x, y, d, label, fill = T.primary) {
		circle(slide, x, y, d, fill);
		text(slide, String(label), {
			x, y, w: d, h: d, align: "center", valign: "middle", bold: true,
			fontFace: F.head, fontSize: Math.round(d * 30), color: isDark(fill) ? "FFFFFF" : T.dark,
		});
	}
	function placeLogo(slide, onDark) {
		const l = onDark ? logoOnDark : logo;
		if (!l) return;
		const h = 0.38;
		const w = Math.min(h * l.ratio, 2.2);
		slide.addImage({ path: l.path, x: W - M - w, y: onDark ? 0.5 : H - 0.62, w, h: w / l.ratio });
	}
	function chrome(slide, { dark = false } = {}) {
		page += 1;
		slide.background = { color: dark ? T.dark : T.background };
		if (dark) return;
		text(slide, footerText, { x: M, y: H - 0.5, w: 7, h: 0.25, fontSize: 9, color: T.muted });
		const right = logo ? W - M - Math.min(0.38 * logo.ratio, 2.2) - 0.25 : W - M;
		text(slide, String(page), { x: right - 1, y: H - 0.5, w: 1, h: 0.25, fontSize: 9, color: T.muted, align: "right" });
		placeLogo(slide, false);
	}
	function heading(slide, title, kicker) {
		if (kicker) text(slide, kicker.toUpperCase(), { x: M, y: TITLE_Y - 0.32, w: CW, h: 0.28, fontSize: 11, bold: true, color: T.primary });
		text(slide, title, { x: M, y: TITLE_Y, w: CW, h: TITLE_H, fontSize: 30, bold: true, fontFace: F.head, color: T.dark, valign: "middle" });
	}
	function notes(slide, o) {
		if (o.notes) slide.addNotes(String(o.notes));
	}
	function contentSlide(o, { titleMax = 60 } = {}) {
		const slide = pres.addSlide();
		chrome(slide);
		heading(slide, str(o.title, "title", titleMax), str(o.kicker, "kicker", 40, { optional: true }));
		notes(slide, o);
		return slide;
	}
	// Abstract motif for dark slides: two soft overlapping circles bleeding off the right edge.
	function orbs(slide, scale = 1) {
		slide.addShape(pres.shapes.OVAL, { objectName: "decor-bleed-1", x: W - 4.6 * scale, y: -1.4 * scale, w: 6.2 * scale, h: 6.2 * scale, fill: { color: T.primary, transparency: 18 }, line: { color: T.primary, width: 0, transparency: 100 } });
		slide.addShape(pres.shapes.OVAL, { objectName: "decor-bleed-2", x: W - 2.6 * scale, y: 2.6 * scale, w: 4.6 * scale, h: 4.6 * scale, fill: { color: T.secondary, transparency: 35 }, line: { color: T.secondary, width: 0, transparency: 100 } });
	}

	const api = {
		pres,
		theme: T,

		// Opening slide. title ≤ 70, subtitle ≤ 120, meta (date · presenter) ≤ 60.
		title(o) {
			const slide = pres.addSlide();
			chrome(slide, { dark: true });
			orbs(slide);
			placeLogo(slide, true);
			if (!logoOnDark && o.brand) text(slide, str(o.brand, "brand", 30), { x: M, y: 0.6, w: 5, h: 0.4, fontSize: 16, bold: true, color: "FFFFFF", fontFace: F.head });
			text(slide, str(o.title, "title", 70), { x: M, y: 2.35, w: 7.9, h: 1.9, fontSize: 44, bold: true, fontFace: F.head, color: "FFFFFF", valign: "bottom" });
			text(slide, str(o.subtitle, "subtitle", 120, { optional: true }), { x: M, y: 4.45, w: 7.4, h: 0.9, fontSize: 20, color: tint(T.dark, 0.72) });
			text(slide, str(o.meta, "meta", 60, { optional: true }), { x: M, y: H - 1.05, w: 7, h: 0.35, fontSize: 13, color: tint(T.dark, 0.55) });
			notes(slide, o);
			return slide;
		},

		// Agenda: 3–8 items, each ≤ 60 characters. Two columns from 5 items on.
		agenda(o) {
			const slide = contentSlide({ title: o.title || "Agenda", kicker: o.kicker, notes: o.notes });
			const items = list(o.items, "items", 3, 8).map((it, i) => str(it, `items[${i}]`, 60));
			const cols = items.length > 4 ? 2 : 1;
			const perCol = Math.ceil(items.length / cols);
			const colW = cols === 2 ? (CW - GAP * 2) / 2 : CW * 0.7;
			const rowH = Math.min(1.05, (BODY_B - BODY_Y - 0.1) / perCol);
			items.forEach((it, i) => {
				const c = Math.floor(i / perCol), r = i % perCol;
				const x = M + c * (colW + GAP * 2), y = BODY_Y + 0.1 + r * rowH;
				text(slide, String(i + 1).padStart(2, "0"), { x, y, w: 0.9, h: rowH - 0.15, fontSize: 28, bold: true, fontFace: F.head, color: T.primary, valign: "middle" });
				text(slide, it, { x: x + 1.0, y, w: colW - 1.0, h: rowH - 0.15, fontSize: 18, color: T.text, valign: "middle" });
				slide.addShape(pres.shapes.LINE, { x: x + 1.0, y: y + rowH - 0.08, w: colW - 1.0, h: 0, line: { color: T.line, width: 0.75 } });
			});
			return slide;
		},

		// Section divider. number (e.g. "02") optional, title ≤ 50, subtitle ≤ 110.
		section(o) {
			const slide = pres.addSlide();
			chrome(slide, { dark: true });
			orbs(slide, 0.75);
			if (o.number !== undefined) text(slide, String(o.number), { x: M, y: 1.7, w: 3, h: 1.2, fontSize: 60, bold: true, fontFace: F.head, color: T.primary });
			text(slide, str(o.title, "title", 50), { x: M, y: 2.95, w: 8, h: 1.3, fontSize: 40, bold: true, fontFace: F.head, color: "FFFFFF", valign: "top" });
			text(slide, str(o.subtitle, "subtitle", 110, { optional: true }), { x: M, y: 4.35, w: 7.4, h: 0.9, fontSize: 18, color: tint(T.dark, 0.7) });
			notes(slide, o);
			return slide;
		},

		// Key points with a takeaway panel. points: 2–5, each { title ≤ 50, text ≤ 140 } or a string ≤ 110.
		// takeaway (optional) { value ≤ 12, label ≤ 90 } — a big number or word on the right.
		points(o) {
			const slide = contentSlide(o);
			const pts = list(o.points, "points", 2, 5).map((p, i) => (typeof p === "string" ? { title: "", text: str(p, `points[${i}]`, 110) } : { title: str(p.title, `points[${i}].title`, 50, { optional: true }), text: str(p.text, `points[${i}].text`, 140, { optional: true }) }));
			const hasPanel = !!o.takeaway;
			const listW = hasPanel ? CW * 0.6 : CW;
			const rowH = Math.min(1.15, (BODY_B - BODY_Y) / pts.length);
			pts.forEach((p, i) => {
				const y = BODY_Y + i * rowH;
				badge(slide, M, y + 0.05, 0.5, i + 1);
				if (p.title) {
					text(slide, p.title, { x: M + 0.75, y, w: listW - 0.75, h: 0.4, fontSize: 17, bold: true, color: T.dark });
					text(slide, p.text, { x: M + 0.75, y: y + 0.4, w: listW - 0.75, h: rowH - 0.5, fontSize: 14, color: T.muted });
				} else {
					text(slide, p.text, { x: M + 0.75, y, w: listW - 0.75, h: rowH - 0.2, fontSize: 16, color: T.text, valign: "middle" });
				}
			});
			if (hasPanel) {
				const px = M + listW + 0.5, pw = CW - listW - 0.5, py = BODY_Y, ph = BODY_B - BODY_Y - 0.2;
				card(slide, px, py, pw, ph, T.primary);
				text(slide, str(o.takeaway.value, "takeaway.value", 12), { x: px + 0.45, y: py + 0.6, w: pw - 0.9, h: 1.5, fontSize: 54, bold: true, fontFace: F.head, color: "FFFFFF", valign: "bottom" });
				text(slide, str(o.takeaway.label, "takeaway.label", 90), { x: px + 0.45, y: py + 2.25, w: pw - 0.9, h: 1.6, fontSize: 16, color: "FFFFFF" });
			}
			return slide;
		},

		// Big numbers. stats: 2–4 of { value ≤ 10, label ≤ 40, detail ≤ 80 }.
		stats(o) {
			const slide = contentSlide(o);
			const stats = list(o.stats, "stats", 2, 4);
			const n = stats.length, cw = (CW - GAP * (n - 1)) / n;
			const lines = (t, perInch) => Math.max(1, Math.ceil(t.length / Math.max(8, Math.floor((cw - 0.8) * perInch))));
			const rows = stats.map((s, i) => ({
				value: str(s.value, `stats[${i}].value`, 10),
				label: str(s.label, `stats[${i}].label`, 40),
				detail: str(s.detail, `stats[${i}].detail`, 80, { optional: true }),
			}));
			const labelLines = Math.max(...rows.map((r) => lines(r.label, 9)));
			const detailLines = Math.max(0, ...rows.map((r) => (r.detail ? lines(r.detail, 12.5) : 0)));
			const labelY = 1.95, detailY = labelY + 0.3 * labelLines + 0.2;
			const ch = detailY + (detailLines ? 0.22 * detailLines + 0.1 : 0) + 0.35;
			const y = BODY_Y + (BODY_B - BODY_Y - ch - (o.source ? 0.5 : 0)) / 2;
			const accents = [T.primary, T.secondary, T.tertiary, T.quaternary];
			rows.forEach((r, i) => {
				const x = M + i * (cw + GAP);
				card(slide, x, y, cw, ch, T.surface);
				circle(slide, x + 0.4, y + 0.45, 0.22, accents[i % 4]);
				text(slide, r.value, { x: x + 0.4, y: y + 0.85, w: cw - 0.8, h: 1.0, fontSize: n === 4 ? 40 : 48, bold: true, fontFace: F.head, color: T.dark, valign: "middle" });
				text(slide, r.label, { x: x + 0.4, y: y + labelY, w: cw - 0.8, h: 0.3 * labelLines + 0.1, fontSize: 15, bold: true, color: T.text });
				if (r.detail) text(slide, r.detail, { x: x + 0.4, y: y + detailY, w: cw - 0.8, h: 0.22 * detailLines + 0.15, fontSize: 12, color: T.muted });
			});
			if (o.source) text(slide, str(o.source, "source", 120), { x: M, y: y + ch + 0.35, w: CW, h: 0.3, fontSize: 10, italic: true, color: T.muted });
			return slide;
		},

		// Cards in a row (3–4) or a 2×2 / 2×3 grid (4–6 with grid: true).
		// cards: { title ≤ 40, text ≤ 160, icon? one or two characters shown in the badge }.
		cards(o) {
			const slide = contentSlide(o);
			const grid = !!o.grid;
			const cards = list(o.cards, "cards", grid ? 4 : 3, grid ? 6 : 4);
			const cols = grid ? (cards.length > 4 ? 3 : 2) : cards.length;
			const rows = Math.ceil(cards.length / cols);
			const cw = (CW - GAP * (cols - 1)) / cols;
			const longest = Math.max(...cards.map((c) => String(c.text || "").length));
			const textLines = Math.ceil(longest / Math.max(18, (cw - 0.7) * (grid ? 13 : 11.5)));
			const want = 0.35 + (grid ? 0.5 : 0.6) + 0.25 + 0.55 + textLines * (grid ? 0.22 : 0.26) + 0.45;
			const ch = Math.min((BODY_B - BODY_Y - GAP * (rows - 1) - 0.1) / rows, Math.max(want, grid ? 1.9 : 2.6));
			const top = BODY_Y + (BODY_B - BODY_Y - (ch * rows + GAP * (rows - 1))) / 2;
			const accents = [T.primary, T.secondary, T.tertiary, T.quaternary];
			cards.forEach((c, i) => {
				const x = M + (i % cols) * (cw + GAP), y = top + Math.floor(i / cols) * (ch + GAP);
				card(slide, x, y, cw, ch, T.background, true);
				slide.addShape(pres.shapes.ROUNDED_RECTANGLE, { x, y, w: cw, h: ch, rectRadius: 0.12, fill: { color: T.background, transparency: 100 }, line: { color: T.line, width: 1 } });
				const d = grid ? 0.5 : 0.6;
				badge(slide, x + 0.35, y + 0.35, d, str(c.icon ?? i + 1, `cards[${i}].icon`, 2), accents[i % 4]);
				const ty = y + 0.35 + d + 0.25;
				text(slide, str(c.title, `cards[${i}].title`, 40), { x: x + 0.35, y: ty, w: cw - 0.7, h: 0.5, fontSize: grid ? 16 : 18, bold: true, color: T.dark });
				text(slide, str(c.text, `cards[${i}].text`, grid ? 110 : 160, { optional: true }), { x: x + 0.35, y: ty + 0.55, w: cw - 0.7, h: Math.max(0.4, y + ch - ty - 0.75), fontSize: grid ? 12 : 14, color: T.muted });
			});
			return slide;
		},

		// Two columns side by side (comparison, before/after, options).
		// left/right: { title ≤ 40, points: 1–5 strings ≤ 90 }, highlight: "left" | "right" (optional).
		compare(o) {
			const slide = contentSlide(o);
			const cw = (CW - GAP * 1.5) / 2, ch = BODY_B - BODY_Y - 0.1;
			["left", "right"].forEach((side, i) => {
				const col = o[side];
				need(col && typeof col === "object", `${side} is required: { title, points }`);
				const hi = o.highlight === side;
				const x = M + i * (cw + GAP * 1.5), fill = hi ? T.dark : T.surface, fg = hi ? "FFFFFF" : T.dark, sub = hi ? tint(T.dark, 0.75) : T.text;
				card(slide, x, BODY_Y, cw, ch, fill);
				text(slide, str(col.title, `${side}.title`, 40), { x: x + 0.45, y: BODY_Y + 0.4, w: cw - 0.9, h: 0.55, fontSize: 20, bold: true, fontFace: F.head, color: fg });
				const pts = list(col.points, `${side}.points`, 1, 5).map((p, j) => str(p, `${side}.points[${j}]`, 90));
				const rowH = Math.min(0.78, (ch - 1.3) / pts.length);
				pts.forEach((p, j) => {
					const y = BODY_Y + 1.2 + j * rowH;
					circle(slide, x + 0.47, y + 0.11, 0.14, hi ? T.secondary : T.primary);
					text(slide, p, { x: x + 0.8, y, w: cw - 1.25, h: rowH - 0.05, fontSize: 15, color: sub });
				});
			});
			return slide;
		},

		// Process or timeline. steps: 3–6 of { label? ≤ 14 (e.g. "Q1" or "Week 1"), title ≤ 28, text ≤ 90 }.
		process(o) {
			const slide = contentSlide(o);
			const steps = list(o.steps, "steps", 3, 6);
			const n = steps.length, sw = CW / n, d = 0.62, blockTop = BODY_Y + (BODY_B - BODY_Y - 3.3) / 2, lineY = blockTop + 0.95;
			slide.addShape(pres.shapes.LINE, { x: M + sw / 2, y: lineY, w: CW - sw, h: 0, line: { color: T.line, width: 2 } });
			steps.forEach((s, i) => {
				const cx = M + i * sw + sw / 2;
				if (s.label) text(slide, str(s.label, `steps[${i}].label`, 14), { x: cx - sw / 2 + 0.1, y: blockTop, w: sw - 0.2, h: 0.3, fontSize: 11, bold: true, color: T.primary, align: "center" });
				badge(slide, cx - d / 2, lineY - d / 2, d, i + 1, i === n - 1 && o.highlightLast ? T.secondary : T.primary);
				text(slide, str(s.title, `steps[${i}].title`, 28), { x: cx - sw / 2 + 0.15, y: lineY + 0.6, w: sw - 0.3, h: 0.6, fontSize: 16, bold: true, color: T.dark, align: "center", valign: "top" });
				text(slide, str(s.text, `steps[${i}].text`, 90, { optional: true }), { x: cx - sw / 2 + 0.15, y: lineY + 1.25, w: sw - 0.3, h: 1.6, fontSize: 12, color: T.muted, align: "center" });
			});
			return slide;
		},

		// Native chart with a takeaway. type: "bar" | "column" | "line" | "pie" | "doughnut".
		// labels: 2–12 categories; series: 1–4 of { name, values }; takeaway ≤ 160; unit optional (e.g. "€k").
		chart(o) {
			const slide = contentSlide(o);
			const labels = list(o.labels, "labels", 2, 12).map(String);
			const series = list(o.series, "series", 1, 4).map((s, i) => {
				need(Array.isArray(s.values) && s.values.length === labels.length, `series[${i}].values needs ${labels.length} numbers, one per label`);
				return { name: str(s.name, `series[${i}].name`, 30), labels, values: s.values.map(Number) };
			});
			const kind = { bar: "bar", column: "bar", line: "line", pie: "pie", doughnut: "doughnut" }[o.type || "column"];
			need(kind, `type must be bar, column, line, pie or doughnut`);
			const round = kind === "pie" || kind === "doughnut";
			need(!round || series.length === 1, `a ${o.type} chart takes one series`);
			const hasNote = !!o.takeaway;
			const chW = hasNote ? CW * 0.64 : CW;
			const palette = [T.primary, T.secondary, T.tertiary, T.quaternary, T.muted, T.dark];
			const opts = {
				x: M, y: BODY_Y, w: chW, h: BODY_B - BODY_Y - 0.1,
				chartColors: round ? palette.slice(0, labels.length) : palette.slice(0, series.length),
				barDir: o.type === "bar" ? "bar" : "col", barGapWidthPct: 60,
				catAxisLabelColor: T.muted, valAxisLabelColor: T.muted, catAxisLabelFontSize: 12, valAxisLabelFontSize: 11,
				catAxisLabelFontFace: F.body, valAxisLabelFontFace: F.body, dataLabelFontFace: F.body, legendFontFace: F.body,
				valGridLine: { color: T.line, size: 0.75 }, catGridLine: { style: "none" },
				catAxisLineShow: false, valAxisLineShow: false,
				showValue: series.length === 1 && kind !== "line", dataLabelColor: T.text, dataLabelFontSize: 11,
				dataLabelPosition: round ? "bestFit" : "outEnd",
				showLegend: series.length > 1 || round, legendPos: "b", legendFontSize: 11, legendColor: T.text,
				lineSize: 3, lineDataSymbol: "circle", lineDataSymbolSize: 7,
				holeSize: 60,
				...(o.unit ? { valAxisLabelFormatCode: `#,##0" ${String(o.unit).replace(/"/g, "")}"`, dataLabelFormatCode: `#,##0" ${String(o.unit).replace(/"/g, "")}"` } : {}),
				...(round ? { showPercent: true, showValue: false } : {}),
			};
			slide.addChart(pres.charts[kind.toUpperCase()], series, opts);
			if (hasNote) {
				const px = M + chW + 0.45, pw = CW - chW - 0.45, ph = BODY_B - BODY_Y - 0.1;
				card(slide, px, BODY_Y, pw, ph, T.surface);
				const label = str(o.takeawayTitle, "takeawayTitle", 30, { optional: true });
				if (label) text(slide, label.toUpperCase(), { x: px + 0.4, y: BODY_Y + 0.45, w: pw - 0.8, h: 0.3, fontSize: 11, bold: true, color: T.primary });
				circle(slide, px + 0.4, BODY_Y + (label ? 0.95 : 0.5), 0.22, T.primary);
				text(slide, str(o.takeaway, "takeaway", 160), { x: px + 0.4, y: BODY_Y + (label ? 1.35 : 0.9), w: pw - 0.8, h: ph - 1.7, fontSize: 18, color: T.dark, bold: true });
			}
			if (o.source) text(slide, str(o.source, "source", 120), { x: M, y: BODY_B - 0.05, w: CW, h: 0.28, fontSize: 10, italic: true, color: T.muted });
			return slide;
		},

		// Table. header: 2–6 columns; rows: 1–8 rows of the same length; cells ≤ 60 characters.
		// align: per-column "l" | "r" | "c" (numbers right); highlightRow: index to emphasise (e.g. a total).
		table(o) {
			const slide = contentSlide(o);
			const header = list(o.header, "header", 2, 6).map((h, i) => str(h, `header[${i}]`, 30));
			const rows = list(o.rows, "rows", 1, 8);
			const align = (o.align || []).map((a) => ({ l: "left", r: "right", c: "center" }[a] || "left"));
			const rowH = Math.min(0.6, (BODY_B - BODY_Y - 0.1) / (rows.length + 1));
			const head = header.map((h, i) => ({ text: h, options: { bold: true, color: "FFFFFF", fill: { color: T.dark }, align: align[i] || "left", fontSize: 13 } }));
			const body = rows.map((r, ri) => {
				need(Array.isArray(r) && r.length === header.length, `rows[${ri}] needs ${header.length} cells`);
				const hi = o.highlightRow === ri;
				return r.map((c, ci) => ({ text: str(c, `rows[${ri}][${ci}]`, 60), options: { bold: hi, color: T.text, fill: { color: hi ? tint(T.primary, 0.85) : ri % 2 ? T.surface : T.background }, align: align[ci] || "left", fontSize: 13 } }));
			});
			const weight = header.map((h, ci) => Math.max(h.length, ...rows.map((r) => String(r[ci]).length), 6));
			const sum = weight.reduce((a, b) => a + b, 0);
			const colW = o.colW || weight.map((w) => (CW * w) / sum);
			slide.addTable([head, ...body], {
				x: M, y: BODY_Y, w: CW, h: rowH * (rows.length + 1), colW, rowH, fontFace: F.body, margin: [0.06, 0.15, 0.06, 0.15], valign: "middle",
				border: { type: "solid", pt: 0.75, color: T.line },
			});
			if (o.source) text(slide, str(o.source, "source", 120), { x: M, y: BODY_B - 0.05, w: CW, h: 0.28, fontSize: 10, italic: true, color: T.muted });
			return slide;
		},

		// A quote or a single statement. quote ≤ 200, author ≤ 60, role ≤ 60.
		quote(o) {
			const slide = pres.addSlide();
			chrome(slide);
			notes(slide, o);
			text(slide, "\u201C", { x: M, y: 0.7, w: 1.6, h: 1.9, fontSize: 110, bold: true, fontFace: F.head, color: T.primary });
			text(slide, str(o.quote, "quote", 200), { x: M + 0.2, y: 2.2, w: CW * 0.82, h: 2.6, fontSize: 30, fontFace: F.head, color: T.dark, valign: "middle" });
			text(slide, str(o.author, "author", 60, { optional: true }), { x: M + 0.2, y: 5.05, w: 8, h: 0.4, fontSize: 16, bold: true, color: T.text });
			text(slide, str(o.role, "role", 60, { optional: true }), { x: M + 0.2, y: 5.45, w: 8, h: 0.35, fontSize: 13, color: T.muted });
			return slide;
		},

		// Closing slide: next steps or a thank-you. title ≤ 50; steps: 0–4 strings ≤ 80; contact ≤ 80.
		closing(o) {
			const slide = pres.addSlide();
			chrome(slide, { dark: true });
			orbs(slide, 0.85);
			placeLogo(slide, true);
			text(slide, str(o.title, "title", 50), { x: M, y: 1.4, w: 8, h: 1.1, fontSize: 40, bold: true, fontFace: F.head, color: "FFFFFF", valign: "bottom" });
			const steps = o.steps ? list(o.steps, "steps", 1, 4).map((s, i) => str(s, `steps[${i}]`, 80)) : [];
			steps.forEach((s, i) => {
				const y = 2.95 + i * 0.72;
				badge(slide, M, y, 0.46, i + 1, T.primary);
				text(slide, s, { x: M + 0.7, y: y - 0.02, w: 7.2, h: 0.5, fontSize: 17, color: "FFFFFF", valign: "middle" });
			});
			text(slide, str(o.contact, "contact", 80, { optional: true }), { x: M, y: H - 1.05, w: 8, h: 0.35, fontSize: 13, color: tint(T.dark, 0.55) });
			notes(slide, o);
			return slide;
		},

		// Write the deck, apply the theme colors and pack it.
		async save(file) {
			need(page > 0, "the deck has no slides");
			fs.mkdirSync(path.dirname(file), { recursive: true });
			await pres.writeFile({ fileName: file });
			await applyTheme(file, schemeOf(T));
			return file;
		},
	};
	return api;
}

// Width/height of a PNG or JPEG, read from its header (no image library needed).
function imageAspect(file) {
	try {
		const b = fs.readFileSync(file);
		if (b.readUInt32BE(0) === 0x89504e47) return b.readUInt32BE(16) / b.readUInt32BE(20);
		if (b[0] === 0xff && b[1] === 0xd8) {
			let i = 2;
			while (i < b.length) {
				const marker = b[i + 1], len = b.readUInt16BE(i + 2);
				if (marker >= 0xc0 && marker <= 0xc3) return b.readUInt16BE(i + 7) / b.readUInt16BE(i + 5);
				i += 2 + len;
			}
		}
	} catch { /* fall through */ }
	return null;
}

const HELP = `deck_kit.js — slide types (each takes one object; optional: kicker ≤ 40 above the title, notes = speaker notes)

createDeck({ title, theme?, logo?, logoOnDark?, footer?, author?, company? })
  theme: { primary, secondary, tertiary, quaternary, dark, text, muted, surface, line, background, headFont, bodyFont }
         hex without #; anything left out keeps the default. Fonts: Arial or Calibri unless the brand names one.
  logo: PNG/JPEG for light slides (bottom right); logoOnDark: a light version for dark slides (top right).
deck.title({ title ≤70, subtitle? ≤120, meta? ≤60, brand? ≤30 })          dark opening slide
deck.agenda({ title?, items: 3–8 × ≤60 })
deck.section({ number?, title ≤50, subtitle? ≤110 })                      dark divider
deck.points({ title ≤60, points: 2–5 × ({title ≤50, text ≤140} | string ≤110), takeaway?: {value ≤12, label ≤90} })
deck.stats({ title, stats: 2–4 × {value ≤10, label ≤40, detail? ≤80}, source? })
deck.cards({ title, cards: 3–4 × {title ≤40, text ≤160, icon? ≤2 chars} })  or grid: true with 4–6 cards (text ≤110)
deck.compare({ title, left: {title ≤40, points 1–5 × ≤90}, right: {...}, highlight?: "left"|"right" })
deck.process({ title, steps: 3–6 × {label? ≤14, title ≤28, text? ≤90}, highlightLast? })
deck.chart({ title, type: column|bar|line|pie|doughnut, labels 2–12, series 1–4 × {name, values}, unit?, takeaway? ≤160, takeawayTitle? ≤30, source? })
deck.table({ title, header 2–6 × ≤30, rows 1–8 × cells ≤60, align?: ["l","r",…], highlightRow?, colW?, source? })
deck.quote({ quote ≤200, author?, role? })
deck.closing({ title ≤50, steps? 1–4 × ≤80, contact? ≤80 })               dark closing slide
await deck.save("/workspace/output/name.pptx")                             writes, applies theme colors

deck.pres is the pptxgenjs instance for a slide the kit has no type for; reuse the grid
(13.333" × 7.5", margin 0.65", body from y 1.75" to 6.65") and deck.theme colors.`;

if (require.main === module) {
	console.log(HELP);
}

module.exports = { createDeck, DEFAULT_THEME, HELP };

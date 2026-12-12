// Extends vitest's `expect` with jest-dom matchers (`toBeDisabled()`,
// `toBeInTheDocument()`, etc.) used throughout `src/test/*.test.tsx` -- none
// of those files import this themselves, so it has to happen once, here, via
// `vitest.config.ts`'s `setupFiles`.
import "@testing-library/jest-dom/vitest";

// React Flow (the flow canvas) measures what it draws: each node's and the
// pane's size (`offsetWidth`/`offsetHeight`), its handles' boxes
// (`getBoundingClientRect`) and the zoom (`DOMMatrixReadOnly`), and only
// once a ResizeObserver reports a node does it draw that node's edges.
// jsdom lays nothing out, so inside a `.react-flow` element sizes come from
// the inline style (React Flow sets each node's) or a fixed default, and a
// ResizeObserver reports such an element right after it is observed.
// Elements outside a `.react-flow` keep jsdom's zero sizes and a silent
// observer: recharts' <ResponsiveContainer> (ui/chart.tsx) only needs
// `new ResizeObserver(...)` not to throw, as tests assert the chart
// renders, not that it resizes.
const FLOW_ROOT = ".react-flow";
const FLOW_DEFAULT_SIZE = 600;
const inFlow = (el: Element) => typeof el.closest === "function" && el.closest(FLOW_ROOT) !== null;
const styleSize = (el: HTMLElement, dim: "width" | "height") =>
  (el.style?.[dim]?.endsWith("px") ? parseFloat(el.style[dim]) : 0) || FLOW_DEFAULT_SIZE;

// Only where there is a DOM: some suites run in plain node.
if (typeof HTMLElement !== "undefined") {
  for (const [prop, dim] of [
    ["offsetWidth", "width"],
    ["offsetHeight", "height"],
  ] as const) {
    const original = Object.getOwnPropertyDescriptor(HTMLElement.prototype, prop);
    Object.defineProperty(HTMLElement.prototype, prop, {
      configurable: true,
      get(this: HTMLElement) {
        return inFlow(this) ? styleSize(this, dim) : (original?.get?.call(this) ?? 0);
      },
    });
  }

  const originalRect = Element.prototype.getBoundingClientRect;
  Element.prototype.getBoundingClientRect = function (this: Element) {
    if (!(this instanceof HTMLElement) || !inFlow(this)) return originalRect.call(this);
    const width = styleSize(this, "width");
    const height = styleSize(this, "height");
    return {
      x: 0,
      y: 0,
      top: 0,
      left: 0,
      right: width,
      bottom: height,
      width,
      height,
      toJSON() {},
    };
  };
}

if (typeof globalThis.DOMMatrixReadOnly === "undefined") {
  // Only the zoom (`m22`) is read, from the viewport's `scale(...)`.
  globalThis.DOMMatrixReadOnly = class DOMMatrixReadOnly {
    m22: number;
    constructor(transform?: string) {
      const scale = /scale\(([\d.]+)\)/.exec(transform ?? "")?.[1];
      this.m22 = scale !== undefined ? Number(scale) : 1;
    }
  } as unknown as typeof DOMMatrixReadOnly;
}

globalThis.ResizeObserver = class ResizeObserver {
  private observed = new Set<Element>();
  constructor(private readonly callback: ResizeObserverCallback) {}
  observe(target: Element) {
    if (!inFlow(target)) return;
    this.observed.add(target);
    // Later, as a browser does: React Flow's own setup (its pane, set in a
    // parent's effect) must be done before a node's size is taken.
    setTimeout(() => {
      if (!this.observed.has(target)) return;
      this.callback(
        [{ target, contentRect: target.getBoundingClientRect() } as unknown as ResizeObserverEntry],
        this as unknown as globalThis.ResizeObserver,
      );
    });
  }
  unobserve(target: Element) {
    this.observed.delete(target);
  }
  disconnect() {
    this.observed.clear();
  }
};

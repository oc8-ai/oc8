import { Component, type ReactElement, type ReactNode } from "react";
import type { RunComponentDTO } from "@/lib/hooks";
import { Cited } from "@/components/cited";
import { DataTable } from "@/components/run-data-table";
import { BarChart, LineChart } from "@/components/run-chart";
import { FollowupCard, ResponsibilityCard } from "@/components/copilot-cards";
import {
  Accordion,
  Callout,
  CardsGrid,
  Checklist,
  CodeBlockComponent,
  Comparison,
  Diff,
  Divider,
  ImageComponent,
  KeyValue,
  NestedRenderer,
  PieChart,
  PlainFallback,
  Quote,
  StatTiles,
  Tabs,
  Timeline,
  Tree,
} from "@/components/run-toolkit";
import {
  DocumentBox,
  ProgressBars,
  StatusCards,
  StepsFlow,
} from "@/components/run-rich-components";

interface RecordCardField {
  label: string;
  value: string;
}

// Props arrive as Record<string, unknown> off the wire (RunComponentDTO.props)
// -- this is the ONE place they are trusted into a concrete shape, and only
// after the backend's own pydantic validation (control_tools.py's
// render_component branch) already accepted them.
function asFields(v: unknown): RecordCardField[] {
  if (!Array.isArray(v)) return [];
  return v.filter(
    (f): f is RecordCardField =>
      typeof f === "object" &&
      f !== null &&
      typeof (f as RecordCardField).label === "string" &&
      typeof (f as RecordCardField).value === "string",
  );
}

// Validate that a URL only uses safe schemes (http/https).
// Reject javascript:, data:, vbscript:, and other potentially dangerous schemes.
function safeLinkUrl(v: unknown): string | null {
  if (typeof v !== "string") return null;
  try {
    const u = new URL(v, window.location.origin);
    return u.protocol === "http:" || u.protocol === "https:" ? v : null;
  } catch {
    return null;
  }
}

export function RecordCard({ props }: { props: Record<string, unknown> }) {
  const title = typeof props.title === "string" ? props.title : "";
  const subtitle = typeof props.subtitle === "string" ? props.subtitle : null;
  const fields = asFields(props.fields);
  const linkLabel = typeof props.link_label === "string" ? props.link_label : null;
  const linkUrl = safeLinkUrl(props.link_url);

  return (
    <section className="rounded-lg border border-border bg-background/40 p-3 text-sm">
      <div className="font-medium">{title}</div>
      {subtitle && <div className="text-xs text-muted-foreground">{subtitle}</div>}
      {fields.length > 0 && (
        <dl className="mt-2 space-y-1">
          {fields.map((f, i) => (
            <div key={i} className="flex justify-between gap-3 text-xs">
              <dt className="text-muted-foreground">{f.label}</dt>
              <dd>
                <Cited text={f.value} />
              </dd>
            </div>
          ))}
        </dl>
      )}
      {linkLabel && linkUrl && (
        <a
          href={linkUrl}
          target="_blank"
          rel="noreferrer"
          className="mt-2 inline-block text-xs text-primary underline"
        >
          {linkLabel}
        </a>
      )}
    </section>
  );
}

// A fixed, compiled mapping from componentKey to renderer -- never a dynamic
// lookup into arbitrary code. A componentKey this registry does not know
// shows its text fields as text (PlainFallback), matching the backend's own COMPONENT_CATALOG
// (oc8.agent.components): the catalogue on each side is the whole trust
// boundary, and both are a short, compiled list.
export const RUN_COMPONENT_REGISTRY: Record<
  string,
  (props: { props: Record<string, unknown> }) => ReactElement | null
> = {
  record_card: RecordCard,
  data_table: DataTable,
  bar_chart: BarChart,
  line_chart: LineChart,
  responsibility_card: ResponsibilityCard,
  followup_card: FollowupCard,
  document: DocumentBox,
  status_cards: StatusCards,
  progress_bars: ProgressBars,
  steps_flow: StepsFlow,
  callout: Callout,
  key_value: KeyValue,
  stat_tiles: StatTiles,
  checklist: Checklist,
  timeline: Timeline,
  comparison: Comparison,
  cards_grid: CardsGrid,
  tabs: Tabs,
  accordion: Accordion,
  code: CodeBlockComponent,
  diff: Diff,
  pie_chart: PieChart,
  quote: Quote,
  divider: Divider,
  image: ImageComponent,
  tree: Tree,
};

/** A renderer that throws on props it cannot read shows them as text
 *  instead of taking the answer around it down. */
class Contained extends Component<
  { componentKey: string; props: Record<string, unknown>; children: ReactNode },
  { failed: boolean }
> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? (
      <PlainFallback componentKey={this.props.componentKey} props={this.props.props} />
    ) : (
      this.props.children
    );
  }
}

/** One component through the registry (an own key only -- never a
 *  prototype lookup). A key this build does not know (a newer server) is
 *  shown as plain text, not dropped. */
export function renderComponent(componentKey: string, props: Record<string, unknown>): ReactNode {
  const safe = typeof props === "object" && props !== null ? props : {};
  const Renderer = Object.prototype.hasOwnProperty.call(RUN_COMPONENT_REGISTRY, componentKey)
    ? RUN_COMPONENT_REGISTRY[componentKey]
    : undefined;
  return (
    <Contained componentKey={componentKey} props={safe}>
      {Renderer ? (
        <Renderer props={safe} />
      ) : (
        <PlainFallback componentKey={componentKey} props={safe} />
      )}
    </Contained>
  );
}

/** The one way a run's rendered components reach the screen -- the chat,
 *  the agent's Live tab and Live Log alike: each through
 *  RUN_COMPONENT_REGISTRY, an unknown componentKey as plain text. Nothing at
 *  all for an empty list. */
export function RunComponents({
  components,
  className = "space-y-3",
}: {
  components: RunComponentDTO[] | null | undefined;
  className?: string;
}) {
  if (!components || components.length === 0) return null;
  return (
    <NestedRenderer.Provider value={renderComponent}>
      <div className={className}>
        {components.map((c, i) => (
          <div key={i} className="min-w-0">
            {renderComponent(c.componentKey, c.props)}
          </div>
        ))}
      </div>
    </NestedRenderer.Provider>
  );
}

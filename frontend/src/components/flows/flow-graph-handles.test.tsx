import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { specToDraft } from "@/components/flows/flow-draft";
import { NODE_HEIGHT, NODE_WIDTH } from "@/components/flows/flow-graph";
import { FlowGraphView } from "@/components/flows/flow-graph-view";
import { HIT_SIZE, hitArea, nodeHandles } from "@/components/flows/flow-graph-shared";
import type { ViewNode } from "@/components/flows/flow-graph-shared";

const spec = {
  trigger: { from_department_id: "d-sales" },
  stages: [{ id: "draft", kind: "agent", agent: { agent_id: "a-ready" } }],
};
const names = { department: (id: string) => id, agent: (id: string) => id };

describe("outcome handles", () => {
  it("carry the hit-area class, narrowed to the gap between neighbours", async () => {
    render(<FlowGraphView draft={specToDraft(spec)} layout={null} names={names} />);
    await screen.findByTestId("graph-stage-draft");
    const handles = document.querySelectorAll(".react-flow__handle.source");
    expect(handles.length).toBeGreaterThan(0);
    handles.forEach((h) => expect(h.classList.contains("oc8-outcome-handle")).toBe(true));
    expect(hitArea(1)["--oc8-hit-w" as never]).toBe(`${HIT_SIZE}px`);
    expect(hitArea(20)["--oc8-hit-w" as never]).toBe(`${NODE_WIDTH / 21}px`);
  });

  it("keep the anchor boxes at the dot's size and centre", () => {
    const node = { data: { outcomes: [{ id: "a" }, { id: "b" }, { id: "c" }] } } as ViewNode;
    const [target, ...sources] = nodeHandles(node);
    expect(target).toMatchObject({ id: "in", x: NODE_WIDTH / 2 - 4, y: -4, width: 8, height: 8 });
    sources.forEach((s, i) =>
      expect(s).toMatchObject({
        x: (NODE_WIDTH * (i + 1)) / 4 - 4,
        y: NODE_HEIGHT - 4,
        width: 8,
        height: 8,
      }),
    );
  });
});

import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { newStageDraft } from "@/components/flows/flow-draft";
import { useDraftHistory } from "@/components/flows/use-draft-history";

const ids = (d: { stages: { id: string }[] }) => d.stages.map((s) => s.id);

describe("useDraftHistory", () => {
  it("changes, undoes, redoes and resets the draft", () => {
    const { result } = renderHook(() => useDraftHistory({ name: "1", stages: [] }));
    expect(result.current.canUndo).toBe(false);
    act(() => result.current.change((d) => ({ ...d, name: "2" })));
    act(() => result.current.change({ name: "5", stages: [] }));
    expect(result.current.draft.name).toBe("5");
    act(() => result.current.undo());
    expect(result.current.draft.name).toBe("2");
    expect(result.current.canRedo).toBe(true);
    act(() => result.current.redo());
    expect(result.current.draft.name).toBe("5");
    act(() => result.current.reset({ name: "0", stages: [] }));
    expect(result.current.draft.name).toBe("0");
    expect(result.current.canUndo).toBe(false);
  });

  it("re-sorts the stages of every change", () => {
    const b = newStageDraft("b");
    b.after = ["a.completed"];
    const a = newStageDraft("a");
    const { result } = renderHook(() => useDraftHistory({ stages: [a] }));
    act(() => result.current.change((d) => ({ ...d, stages: [b, ...d.stages] })));
    expect(ids(result.current.draft)).toEqual(["a", "b"]);
    act(() => result.current.reset({ stages: [b, a] }));
    expect(ids(result.current.draft)).toEqual(["a", "b"]);
  });

  it("makes changes with the same merge key in a row one step, until sealed", () => {
    const { result } = renderHook(() => useDraftHistory({ name: "", stages: [] }));
    for (const name of ["a", "ab", "abc"]) {
      act(() => result.current.change((d) => ({ ...d, name }), "s1:title"));
    }
    act(() => result.current.seal());
    act(() => result.current.change((d) => ({ ...d, name: "abcd" }), "s1:title"));
    act(() => result.current.change((d) => ({ ...d, name: "x" }), "s1:detail"));
    act(() => result.current.undo());
    expect(result.current.draft.name).toBe("abcd");
    act(() => result.current.undo());
    expect(result.current.draft.name).toBe("abc");
    act(() => result.current.undo());
    expect(result.current.draft.name).toBe("");
    expect(result.current.canUndo).toBe(false);
  });
});

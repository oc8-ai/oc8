import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { useDraftHistory } from "@/components/flows/use-draft-history";

describe("useDraftHistory", () => {
  it("changes, undoes, redoes and resets the draft", () => {
    const { result } = renderHook(() => useDraftHistory({ n: 1 }));
    expect(result.current.canUndo).toBe(false);
    act(() => result.current.change((d) => ({ n: d.n + 1 })));
    act(() => result.current.change({ n: 5 }));
    expect(result.current.draft).toEqual({ n: 5 });
    act(() => result.current.undo());
    expect(result.current.draft).toEqual({ n: 2 });
    expect(result.current.canRedo).toBe(true);
    act(() => result.current.redo());
    expect(result.current.draft).toEqual({ n: 5 });
    act(() => result.current.reset({ n: 0 }));
    expect(result.current.draft).toEqual({ n: 0 });
    expect(result.current.canUndo).toBe(false);
  });
});

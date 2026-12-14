import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const post = vi.fn();
const put = vi.fn();
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      post: (...a: unknown[]) => post(...a),
      put: (...a: unknown[]) => put(...a),
    },
  };
});

import { ApiError } from "@/lib/api";
import {
  anyPending,
  draftFromDTO,
  pollDelay,
  setForSave,
  useGuardrailCatalog,
  useInterpretRule,
  useSaveAgentGuardrails,
} from "@/lib/guardrails-api";

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

describe("guardrails-api", () => {
  beforeEach(() => {
    post.mockReset();
    put.mockReset();
  });

  it("backs off while a status is pending", () => {
    expect([0, 1, 2, 3, 4, 5].map(pollDelay)).toEqual([2000, 4000, 8000, 16000, 30000, 30000]);
    const status = (check: "pending" | "checkable") => ({ check, detail: {} });
    const r = {
      id: "a",
      scope: {},
      state: "never" as const,
      conditions: [],
      accepted: true,
      origin: "user" as const,
    };
    expect(anyPending([{ ...r, status: status("checkable") }])).toBe(false);
    expect(anyPending([{ ...r, status: status("pending") }])).toBe(true);
  });

  it("saves without statuses or locks", async () => {
    put.mockResolvedValue({
      basic: "vorsichtig",
      rules: [],
      actions: [],
      adminRows: [],
      mayEdit: true,
      internalDomains: [],
    });
    const { result } = renderHook(() => useSaveAgentGuardrails("ag-1"), { wrapper });
    const set = {
      basic: "vorsichtig" as const,
      rules: [
        {
          id: "a",
          scope: { connection: "email" },
          state: "never" as const,
          conditions: [],
          accepted: true,
          origin: "user" as const,
          status: { check: "checkable" as const, detail: {} },
          locked: false,
        },
      ],
    };
    result.current.mutate(set);
    await waitFor(() => expect(put).toHaveBeenCalled());
    expect(put).toHaveBeenCalledWith("/agents/ag-1/guardrails", setForSave(set));
    const body = put.mock.calls[0][1] as { rules: Record<string, unknown>[] };
    expect(body.rules[0]).not.toHaveProperty("status");
    expect(body.rules[0]).not.toHaveProperty("locked");
  });

  it("sends the agent with the catalog request, and waits without one", async () => {
    post.mockResolvedValue({ actions: [], internalDomains: ["firma.de"] });
    const { result, rerender } = renderHook(
      ({ target }: { target: { agentId: string } | null }) =>
        useGuardrailCatalog(["email"], target),
      { wrapper, initialProps: { target: null as { agentId: string } | null } },
    );
    expect(post).not.toHaveBeenCalled();
    rerender({ target: { agentId: "ag-1" } });
    await waitFor(() => expect(result.current.data?.internalDomains).toEqual(["firma.de"]));
    expect(post).toHaveBeenCalledWith("/guardrails/catalog", {
      connections: ["email"],
      agentId: "ag-1",
    });
  });

  it("reads a draft, and returns null when the text is not understood", async () => {
    post.mockResolvedValueOnce({
      draft: {
        id: "r-1",
        scope: { connection: "email", tool: null, kind: null, exceptTools: [], ownAction: null },
        state: "never",
        conditions: [],
        accepted: false,
        origin: "user",
        status: { check: "checkable", detail: {} },
        locked: false,
      },
      understoodAs: { de: "E-Mail: nie", en: "E-Mail: never" },
      via: "model",
      hints: [],
    });
    const { result } = renderHook(() => useInterpretRule(), { wrapper });
    const draft = await result.current.mutateAsync({
      text: "nie",
      connections: ["email"],
      target: { departmentId: "d-1" },
    });
    expect(draft?.understoodAsDe).toBe("E-Mail: nie");
    expect(draft?.rule).not.toHaveProperty("status");
    expect(post).toHaveBeenCalledWith(
      "/guardrails/interpret",
      expect.objectContaining({ text: "nie", departmentId: "d-1" }),
    );

    post.mockRejectedValueOnce(new ApiError("x", 422, { detail: { error: "not_understood" } }));
    await expect(
      result.current.mutateAsync({ text: "???", connections: [], target: { agentId: "a" } }),
    ).resolves.toBeNull();
  });

  it("turns the draft DTO into a rule without status", () => {
    const d = draftFromDTO({
      draft: {
        id: "x",
        scope: {},
        state: "approval",
        conditions: [],
        accepted: false,
        origin: "user",
      },
      understoodAs: { de: "a", en: "b" },
      via: "instant",
    });
    expect(d).toMatchObject({
      understoodAsDe: "a",
      understoodAsEn: "b",
      via: "instant",
      hints: [],
    });
  });
});

import {
  setupError,
  useCheckRules,
  useRecordValue,
  useResolveOwnAction,
  useRetestRule,
} from "@/lib/guardrails-api";

const OWN = {
  id: "oa_1",
  label: "Angebote bestätigen",
  connection: "odoo",
  tool: "update_record",
  match: { model: "sale.order", "values.state": "sale" },
};

describe("guardrails-api, stage 2", () => {
  beforeEach(() => {
    post.mockReset();
    put.mockReset();
  });

  it("setForSave sends own actions", () => {
    const set = { basic: "ausgewogen" as const, rules: [], ownActions: [OWN] };
    expect(setForSave(set).ownActions).toHaveLength(1);
    expect(setForSave({ basic: "ausgewogen", rules: [] }).ownActions).toEqual([]);
  });

  it("sends the editor's own actions to the check, even none", async () => {
    post.mockResolvedValue([]);
    const { result } = renderHook(() => useCheckRules(), { wrapper });
    await result.current.mutateAsync({
      rules: [],
      connections: ["odoo"],
      target: { agentId: "ag-1" },
      ownActions: [],
    });
    expect(post).toHaveBeenCalledWith("/guardrails/check", {
      rules: [],
      connections: ["odoo"],
      agentId: "ag-1",
      ownActions: [],
    });
  });

  it("reads the chosen value with the check path and the example", async () => {
    post.mockResolvedValue({ path: "record.amount_total", type: "number", value: 3240 });
    const { result } = renderHook(() => useRecordValue("ag-1"), { wrapper });
    const checkPath = {
      readTool: "get_record",
      fromCall: { record_id: "record_id" },
      idArg: "record_id",
      responseId: "record.id",
      field: "record.amount_total",
    };
    await result.current.mutateAsync({ connection: "odoo", checkPath, exampleId: 412 });
    expect(post).toHaveBeenCalledWith("/agents/ag-1/guardrails/record-value", {
      connection: "odoo",
      checkPath,
      exampleId: 412,
    });
  });

  it("answers null when the words are no own action", async () => {
    post.mockRejectedValue(new ApiError("x", 422, { detail: { error: "not_understood" } }));
    const { result } = renderHook(() => useResolveOwnAction("ag-1"), { wrapper });
    await expect(result.current.mutateAsync({ text: "irgendwas" })).resolves.toBeNull();
  });

  it("retests with the example id only when one is given", async () => {
    post.mockResolvedValue(undefined);
    const { result } = renderHook(() => useRetestRule("ag-1"), { wrapper });
    await result.current.mutateAsync({ ruleId: "r-1" });
    await result.current.mutateAsync({ ruleId: "r-1", exampleId: "RE-1" });
    expect(post.mock.calls).toEqual([
      ["/agents/ag-1/guardrails/rules/r-1/retest", {}],
      ["/agents/ag-1/guardrails/rules/r-1/retest", { exampleId: "RE-1" }],
    ]);
  });

  it("reads a setup refusal's code", () => {
    expect(setupError(new ApiError("x", 422, { detail: { error: "invalid_example_id" } }))).toEqual(
      { code: "invalid_example_id" },
    );
    expect(
      setupError(
        new ApiError("x", 422, { detail: { error: "record_unusable", reason: "id_mismatch" } }),
      ),
    ).toEqual({ code: "record_unusable", reason: "id_mismatch" });
    expect(setupError(new ApiError("x", 429, { detail: { error: "too_many_reads" } }))).toEqual({
      code: "too_many_reads",
    });
    expect(setupError(new ApiError("x", 429, undefined))).toEqual({ code: "too_many_reads" });
    const waited = new ApiError("x", 429, { detail: { error: "too_many_reads" } });
    waited.retryAfter = 23;
    expect(setupError(waited)).toEqual({ code: "too_many_reads", retryAfter: 23 });
    expect(setupError(new Error("x"))).toBeNull();
  });
});

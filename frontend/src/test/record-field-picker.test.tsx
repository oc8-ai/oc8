import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const post = vi.fn();
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, post: (...a: unknown[]) => post(...a) } };
});

import { ApiError } from "@/lib/api";
import { RecordFieldPicker } from "@/components/guardrails/record-field-picker";
import { LanguageProvider } from "@/lib/i18n";
import type { CheckPath, FieldOption } from "@/lib/guardrail-rules";

const BASE: CheckPath = {
  readTool: "get_record",
  fromCall: { record_id: "record_id" },
  idArg: "record_id",
  fixed: { model: "account.move" },
  callGuard: { model: "account.move" },
  responseId: "record.id",
  field: "record",
};
const CHOSEN: CheckPath = {
  ...BASE,
  fixed: { model: "account.move", fields: ["amount_total"] },
  field: "record.amount_total",
};
const AMOUNT: FieldOption = {
  ref: { source: "record", checkPath: CHOSEN },
  label: "Gesamtbetrag",
  type: "number",
  ops: ["gt", "lt", "between"],
  money: true,
};
/** What the server would answer; the sample never carries a value. */
const SAMPLE = [
  { path: "record.id", type: "number" },
  { path: "record.amount_total", type: "number" },
  { path: "record.ref", type: "text" },
  { path: "record.note", type: null },
];
/** A server that wrongly sends values along: none of them may render. */
const HOSTILE_SAMPLE = SAMPLE.map((f) => ({ ...f, value: "SECRET-77", preview: "SECRET-77" }));
const HOSTILE_VALUE = {
  path: "record.amount_total",
  type: "number",
  value: 3240,
  record: { ref: "SECRET-77" },
  preview: "SECRET-77",
};

type Answers = Partial<Record<string, (body: Record<string, unknown>) => unknown>>;

function serve(answers: Answers) {
  post.mockImplementation(async (url: string, body: Record<string, unknown>) => {
    const name = url.split("/guardrails/")[1];
    const answer = answers[name];
    if (!answer) throw new Error(`unexpected ${url}`);
    return answer(body);
  });
}

function calls(name: string): Record<string, unknown>[] {
  return post.mock.calls
    .filter(([url]) => String(url).endsWith(`/guardrails/${name}`))
    .map(([, body]) => body as Record<string, unknown>);
}

function renderPicker(capa = true) {
  const onPick = vi.fn();
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <LanguageProvider>
        <RecordFieldPicker
          agentId="ag-1"
          connection="odoo"
          tool="update_record"
          capa={capa}
          readToolLabel={() => "Datensatz lesen"}
          onPick={onPick}
        />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  return onPick;
}

async function readExample(entity?: string) {
  if (entity) {
    fireEvent.change(await screen.findByLabelText("Datensatz-Art"), {
      target: { value: entity },
    });
  }
  fireEvent.change(await screen.findByLabelText("Beispiel-Nummer"), { target: { value: "412" } });
  fireEvent.click(screen.getByRole("button", { name: "Beispiel lesen" }));
}

describe("RecordFieldPicker", () => {
  beforeEach(() => {
    window.localStorage.setItem("oc8-lang", "de");
    post.mockReset();
  });

  it("lists schema fields and picks one", async () => {
    serve({ "record-fields": () => [AMOUNT] });
    const onPick = renderPicker();
    fireEvent.click(await screen.findByRole("button", { name: "Gesamtbetrag" }));
    // The schema says it is money: the form shows its values in euros.
    expect(onPick).toHaveBeenCalledWith(AMOUNT.ref, "Gesamtbetrag", "number", true);
    expect(onPick.mock.calls[0][0].checkPath.field).toBe("record.amount_total");
    expect(calls("record-value")).toEqual([]);
  });

  it("asks a generic connection's person to confirm the read reads the same record", async () => {
    serve({ "record-fields": () => [AMOUNT] });
    const onPick = renderPicker(false);
    const field = await screen.findByRole("button", { name: "Gesamtbetrag" });
    expect(field).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: /Datensatz lesen liest dieselbe Art/ }));
    fireEvent.click(field);
    expect(onPick).toHaveBeenCalledTimes(1);
  });

  it("is not available on a generic connection without fields", async () => {
    serve({ "record-fields": () => [] });
    renderPicker(false);
    expect(
      await screen.findByText("Für diese Verbindung hier nicht verfügbar"),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Beispiel-Nummer")).toBeNull();
  });

  it("falls back to the sample when the schema is empty", async () => {
    serve({
      "record-fields": () => [],
      "record-check-path": (body) => {
        if (!body.entity) {
          throw new ApiError("x", 422, { detail: { error: "entity_required" } });
        }
        return body.field ? CHOSEN : BASE;
      },
      "record-sample": () => SAMPLE,
      "record-value": () => ({ path: "record.amount_total", type: "number", value: 3240 }),
    });
    const onPick = renderPicker();
    await readExample();
    // The system names its records by kind: oc8 asks for it.
    expect(await screen.findByText(/Bitte die Datensatz-Art angeben/)).toBeInTheDocument();
    await readExample("account.move");
    fireEvent.click(await screen.findByRole("button", { name: "record.amount_total" }));
    await waitFor(() =>
      expect(onPick).toHaveBeenCalledWith(
        { source: "record", checkPath: CHOSEN },
        "record.amount_total",
        "number",
      ),
    );
    expect(calls("record-sample")).toEqual([
      { connection: "odoo", checkPath: BASE, exampleId: 412 },
    ]);
    expect(calls("record-check-path").at(-1)).toEqual({
      connection: "odoo",
      tool: "update_record",
      entity: "account.move",
      field: "record.amount_total",
    });
  });

  it("shows keys without values, then only the chosen value", async () => {
    serve({
      "record-fields": () => [],
      "record-check-path": (body) => (body.field ? CHOSEN : BASE),
      "record-sample": () => HOSTILE_SAMPLE,
      "record-value": () => HOSTILE_VALUE,
    });
    renderPicker();
    await readExample();
    const tree = await screen.findByRole("list", { name: "Felder des Beispiels" });
    // Names and types only: no value of the record anywhere.
    expect(tree).toHaveTextContent("amount_total");
    expect(tree).toHaveTextContent("Zahl");
    expect(document.body.textContent).not.toMatch(/3[.,]?240|412,|Wert im Beispiel|SECRET-77/);
    expect(document.body.innerHTML).not.toContain("SECRET-77");
    expect(calls("record-value")).toEqual([]);

    fireEvent.click(screen.getByRole("button", { name: "record.amount_total" }));
    expect(await screen.findByTestId("record-value")).toHaveTextContent(
      /^Wert im Beispiel: 3\.240$/,
    );
    expect(calls("record-value")).toEqual([
      { connection: "odoo", checkPath: CHOSEN, exampleId: 412, boolean: false },
    ]);
    expect(document.body.textContent?.match(/3\.240/g)).toHaveLength(1);
    expect(document.body.innerHTML).not.toContain("SECRET-77");
    // A field whose type the example does not say cannot be chosen.
    expect(screen.getByRole("button", { name: "record.note" })).toBeDisabled();
  });

  it("lets a person who may not see the record type the field", async () => {
    serve({
      "record-fields": () => [],
      "record-check-path": (body) => {
        if (!body.entity) {
          throw new ApiError("x", 422, { detail: { error: "entity_required" } });
        }
        return body.field ? CHOSEN : BASE;
      },
      "record-sample": () => {
        throw new ApiError("x", 422, { detail: { error: "no_data_access" } });
      },
    });
    const onPick = renderPicker();
    await readExample();
    await readExample("account.move");
    expect(
      await screen.findByText("Du darfst diese Daten im System nicht sehen"),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Technischer Feldname"), {
      target: { value: "amount_total" },
    });
    fireEvent.change(screen.getByLabelText("Art des Feldes"), { target: { value: "number" } });
    fireEvent.click(screen.getByRole("button", { name: "Feld verwenden" }));
    await waitFor(() =>
      expect(onPick).toHaveBeenCalledWith(
        { source: "record", checkPath: CHOSEN },
        "record.amount_total",
        "number",
      ),
    );
    expect(calls("record-check-path").at(-1)).toEqual({
      connection: "odoo",
      tool: "update_record",
      entity: "account.move",
      field: "record.amount_total",
    });
    expect(calls("record-value")).toEqual([]);
  });

  it("says why the sample could not be read", async () => {
    serve({
      "record-fields": () => [],
      "record-check-path": () => BASE,
      "record-sample": () => {
        throw new ApiError("x", 429, { detail: { error: "too_many_reads" } });
      },
    });
    renderPicker();
    await readExample();
    expect(
      await screen.findByText("Gerade wurde zu oft gelesen; bitte in einer Minute noch einmal"),
    ).toBeInTheDocument();
  });

  it("names the wait when the server says how long", async () => {
    serve({
      "record-fields": () => [],
      "record-check-path": () => BASE,
      "record-sample": () => {
        const err = new ApiError("x", 429, { detail: { error: "too_many_reads" } });
        err.retryAfter = 23;
        throw err;
      },
    });
    renderPicker();
    await readExample();
    expect(
      await screen.findByText("Zu viele Leseversuche, bitte in 23 Sekunden erneut"),
    ).toBeInTheDocument();
  });
});

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { NameInUseDialog } from "@/components/connections/name-in-use-dialog";
import { saveErrorText } from "@/components/connections/texts";
import { ApiError } from "@/lib/api";
import { withConfirmedNames } from "@/lib/confirmed-names";
import { connectFailureText } from "@/lib/failure-text";

vi.mock("@/lib/i18n", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/lib/i18n")>();
  return { ...original, useT: () => (_en: string, de: string) => de };
});

const de = (_en: string, german: string) => german;
const refusal = (over: object = {}) =>
  new ApiError("rules still use it", 409, {
    detail: "rules still use it",
    code: "system_name_in_use",
    name: "billing",
    departments: ["Vertrieb"],
    agents: ["Nora"],
    others: false,
    ...over,
  });

describe("a name that rules still use", () => {
  const send = vi.fn();
  beforeEach(() => {
    send.mockReset();
  });

  it("is asked about, and sent again with the answer", async () => {
    send.mockRejectedValueOnce(refusal()).mockResolvedValueOnce("made");
    render(<NameInUseDialog />);
    const made = withConfirmedNames(send);
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent("Sind die Regeln für „billing“ für dieses System gedacht?");
    expect(dialog).toHaveTextContent("Abteilungen: Vertrieb. Agenten: Nora.");
    fireEvent.click(screen.getByRole("button", { name: "Ja, Regeln übernehmen" }));
    await expect(made).resolves.toBe("made");
    expect(send.mock.calls).toEqual([[{}], [{ confirmedNames: ["billing"] }]]);
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
  });

  it("stays refused on a no", async () => {
    const error = refusal();
    send.mockRejectedValue(error);
    render(<NameInUseDialog />);
    const made = withConfirmedNames(send).catch((e: unknown) => e);
    fireEvent.click(await screen.findByRole("button", { name: "Nein, abbrechen" }));
    expect(await made).toBe(error);
    expect(send).toHaveBeenCalledTimes(1);
  });

  it("asks nothing about another refusal, or where nobody can be asked", async () => {
    const taken = refusal({ code: "system_name_taken" });
    send.mockRejectedValue(taken);
    const { unmount } = render(<NameInUseDialog />);
    await expect(withConfirmedNames(send)).rejects.toBe(taken);
    unmount();
    send.mockRejectedValue(refusal());
    await expect(withConfirmedNames(send)).rejects.toThrow("rules still use it");
  });

  it("says who uses it, and what to do", () => {
    expect(connectFailureText(refusal(), de, "x")).toMatch(
      /^Regeln für ein anderes System .*Vertrieb.*Nora\..*anderen Namen.*Capas/,
    );
    const hidden = refusal({ departments: [], agents: [], others: true });
    expect(connectFailureText(hidden, de, "x")).toContain("die du nicht sehen darfst");
    const archived = refusal({
      archivedDepartments: ["Lager"],
      agents: [],
      archivedAgents: ["Ada"],
    });
    expect(connectFailureText(archived, de, "x")).toContain(
      "Abteilungen: Vertrieb, Lager (archiviert). Agenten: Ada (archiviert).",
    );
    // The assistant that connects a system does not ask; it says so too.
    expect(saveErrorText(refusal(), de)).toContain("bestätige das dort");
    expect(connectFailureText(refusal({ code: "system_name_given" }), de, "x")).toMatch(
      /inzwischen den Namen/,
    );
  });
});

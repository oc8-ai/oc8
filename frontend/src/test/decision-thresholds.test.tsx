// Decision thresholds on the Models page (GET/PUT /settings/decision-thresholds):
// one row per purpose with its current value and default; `model:manage`
// changes them, an empty field means the default.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));
const may = vi.hoisted(() => ({ manage: true, view: true }));

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  api,
}));
vi.mock("@/lib/governance-hooks", async (orig) => ({
  ...(await orig<typeof import("@/lib/governance-hooks")>()),
  useMay: () => (permission: string) => (permission === "model:view" ? may.view : may.manage),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { DecisionThresholdsPanel } from "@/components/decision-thresholds-panel";

const STORED = {
  thresholds: [
    { purpose: "trigger.precondition", value: 0.9, default: 0.8, overridden: true },
    { purpose: "router.complexity", value: 0.8, default: 0.8, overridden: false },
  ],
  min: 0.5,
  max: 0.99,
};

function wrap(ui: React.ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

beforeEach(() => {
  may.manage = true;
  may.view = true;
  api.get.mockReset().mockImplementation(async (path: string) => {
    if (path === "/settings/decision-thresholds") return STORED;
    throw new Error(`unexpected GET ${path}`);
  });
  api.put.mockReset().mockResolvedValue(STORED);
});

describe("DecisionThresholdsPanel", () => {
  it("shows one row per purpose with its value and default", async () => {
    wrap(<DecisionThresholdsPanel />);
    const trigger = (await screen.findByRole("spinbutton", {
      name: "Trigger conditions",
    })) as HTMLInputElement;
    await waitFor(() => expect(trigger.value).toBe("0.9"));
    const auto = screen.getByRole("spinbutton", {
      name: "Auto mode: how demanding a message is",
    }) as HTMLInputElement;
    // Not overridden: empty, the default as the placeholder.
    expect(auto.value).toBe("");
    expect(auto.placeholder).toBe("0.8");
    expect(screen.getAllByText("Default: 0.8")).toHaveLength(2);
  });

  it("saves a new value and a reset to the default", async () => {
    wrap(<DecisionThresholdsPanel />);
    const trigger = (await screen.findByRole("spinbutton", {
      name: "Trigger conditions",
    })) as HTMLInputElement;
    await waitFor(() => expect(trigger.value).toBe("0.9"));
    fireEvent.change(
      screen.getByRole("spinbutton", { name: "Auto mode: how demanding a message is" }),
      { target: { value: "0.7" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Reset to the default (Trigger conditions)" }),
    );
    expect(trigger.value).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith("/settings/decision-thresholds", {
        thresholds: { "trigger.precondition": null, "router.complexity": 0.7 },
      }),
    );
  });

  it("refuses a value out of range", async () => {
    wrap(<DecisionThresholdsPanel />);
    const trigger = (await screen.findByRole("spinbutton", {
      name: "Trigger conditions",
    })) as HTMLInputElement;
    await waitFor(() => expect(trigger.value).toBe("0.9"));
    fireEvent.change(trigger, { target: { value: "1" } });
    expect(screen.getByText("Use a value from 0.5 to 0.99.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("is read-only without model:manage", async () => {
    may.manage = false;
    wrap(<DecisionThresholdsPanel />);
    const trigger = await screen.findByRole("spinbutton", { name: "Trigger conditions" });
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    expect(trigger).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
  });

  it("asks nothing without model:view", () => {
    may.view = false;
    may.manage = false;
    const { container } = wrap(<DecisionThresholdsPanel />);
    expect(container).toBeEmptyDOMElement();
    expect(api.get).not.toHaveBeenCalled();
  });
});

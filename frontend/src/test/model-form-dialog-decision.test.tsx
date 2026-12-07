// Decision models (oc8.decide): the "Decision" capability is offered only for a
// decision provider, the "use for decisions" checkbox sends usedForDecisions,
// and a decision model never shows up where a chat or agent model is picked.
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi, beforeEach } from "vitest";
import type { ModelDTO, ModelProviderDTO, ModelWriteBody } from "@/lib/hooks";
import { chatModels, isDecisionModel } from "@/lib/model-capability";

const modelsMock = vi.fn();
const providersMock = vi.fn();
const credentialsMock = vi.fn();
const modelPricesMock = vi.fn();
const createModelMutateAsync = vi.fn();
const updateModelMutateAsync = vi.fn();

vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useModels: () => modelsMock(),
    useModelProviders: () => providersMock(),
    useCredentials: () => credentialsMock(),
    useCreateModel: () => ({ mutateAsync: createModelMutateAsync, isPending: false }),
    useUpdateModel: () => ({ mutateAsync: updateModelMutateAsync, isPending: false }),
    useReasoningSupport: () => ({ data: undefined }),
  };
});

vi.mock("@/lib/governance-hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/governance-hooks")>();
  return { ...actual, useMay: () => () => true };
});

vi.mock("@/lib/model-prices-hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/model-prices-hooks")>();
  return {
    ...actual,
    useModelPrices: () => modelPricesMock(),
    useCreateModelPrice: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useDeactivateModelPrice: () => ({ mutateAsync: vi.fn(), isPending: false }),
  };
});

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { ModelsPage } from "@/routes/models";

const PROVIDERS: ModelProviderDTO[] = [
  { canonical: "openai", locality: "cloud", available: true },
  {
    canonical: "typesafe",
    locality: "cloud",
    available: true,
    label: "TypeSafe Jev (decision model)",
    decision: true,
  },
];

function model(overrides: Partial<ModelDTO> = {}): ModelDTO {
  return {
    id: "d1",
    provider: "typesafe",
    name: "Jev",
    status: "healthy",
    costTier: "$",
    latency: "-",
    assignedTo: [],
    note: "",
    model: "jev-latest",
    locality: "cloud",
    displayName: null,
    usedByCopilot: false,
    usedForDecisions: false,
    capability: "decision",
    chatEnabled: false,
    credentialId: null,
    healthError: null,
    healthCheckedAt: null,
    ...overrides,
  };
}

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ModelsPage />
    </QueryClientProvider>,
  );
}

function providerSelect(): HTMLSelectElement {
  const select = screen
    .getAllByRole("combobox")
    .find((el) => el.querySelector('option[value="typesafe"]') !== null);
  return select as HTMLSelectElement;
}

describe("Model form dialog for a decision model", () => {
  beforeEach(() => {
    credentialsMock.mockReset().mockReturnValue({ data: [] });
    providersMock.mockReset().mockReturnValue({ data: PROVIDERS });
    modelPricesMock.mockReset().mockReturnValue({ data: [] });
    modelsMock.mockReset().mockReturnValue({ data: [] });
    createModelMutateAsync.mockReset().mockResolvedValue({});
    updateModelMutateAsync.mockReset().mockResolvedValue({});
  });

  it("offers the Decision capability only for a decision provider", () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: /new model/i }));

    fireEvent.change(providerSelect(), { target: { value: "openai" } });
    expect(screen.queryByRole("option", { name: "Decision" })).toBeNull();
    expect(screen.queryByText("Use this model for decisions")).toBeNull();

    fireEvent.change(providerSelect(), { target: { value: "typesafe" } });
    expect(screen.getByRole("option", { name: "Decision" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "Chat" })).toBeNull();
    expect(screen.getByText("Use this model for decisions")).toBeInTheDocument();
    expect(screen.queryByText("Use this model for the Copilot")).toBeNull();
    expect(
      screen.getByText("Local only counts if the address is in your own network."),
    ).toBeInTheDocument();
  });

  it("sends the decision capability and usedForDecisions", async () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: /new model/i }));
    fireEvent.change(providerSelect(), { target: { value: "typesafe" } });
    fireEvent.change(screen.getByPlaceholderText(/llama3\.1:8b/), {
      target: { value: "jev-latest" },
    });
    fireEvent.click(screen.getByLabelText("Use this model for decisions"));
    const dialog = screen.getByText("Use this model for decisions").closest(".shadow-2xl")!;
    fireEvent.click(within(dialog as HTMLElement).getByRole("button", { name: /^add model$/i }));

    await waitFor(() => expect(createModelMutateAsync).toHaveBeenCalled());
    const body = createModelMutateAsync.mock.calls[0][0] as ModelWriteBody;
    expect(body.provider).toBe("typesafe");
    expect(body.capability).toBe("decision");
    expect(body.usedForDecisions).toBe(true);
    expect(body.usedByCopilot).toBe(false);
    expect(body.chatEnabled).toBe(false);
  });

  it("prefills the checkbox on edit and can clear it", async () => {
    modelsMock.mockReturnValue({ data: [model({ usedForDecisions: true })] });
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: /edit/i }));
    const box = screen.getByLabelText("Use this model for decisions") as HTMLInputElement;
    expect(box.checked).toBe(true);
    fireEvent.click(box);
    fireEvent.click(screen.getByRole("button", { name: /save changes/i }));
    await waitFor(() => expect(updateModelMutateAsync).toHaveBeenCalled());
    const body = updateModelMutateAsync.mock.calls[0][0] as ModelWriteBody;
    expect(body.usedForDecisions).toBe(false);
    expect(body.capability).toBe("decision");
  });

  it("shows a decision model's capability instead of the chat switch", () => {
    modelsMock.mockReturnValue({ data: [model()] });
    renderPage();
    const row = screen.getByText("Jev").closest("tr")!;
    expect(within(row).getByText("Decision")).toBeInTheDocument();
  });
});

async function createThroughWizard() {
  fireEvent.click(screen.getAllByRole("button", { name: /add model provider/i })[0]);
  const tile = screen.getByRole("button", { name: /^. typesafe(cloud|local)/ });
  const wizard = tile.closest(".shadow-2xl")!;
  fireEvent.click(tile);
  fireEvent.click(within(wizard as HTMLElement).getByRole("button", { name: /continue/i }));
  fireEvent.change(within(wizard as HTMLElement).getByPlaceholderText("llama3.1:8b"), {
    target: { value: "jev-latest" },
  });
  fireEvent.click(within(wizard as HTMLElement).getByRole("button", { name: /continue/i }));
  fireEvent.click(within(wizard as HTMLElement).getByRole("button", { name: /add model/i }));
  await waitFor(() => expect(createModelMutateAsync).toHaveBeenCalled());
  return createModelMutateAsync.mock.calls[0][0] as ModelWriteBody;
}

describe("Add-provider wizard with a decision provider", () => {
  beforeEach(() => {
    credentialsMock.mockReset().mockReturnValue({ data: [] });
    providersMock.mockReset().mockReturnValue({ data: PROVIDERS });
    modelPricesMock.mockReset().mockReturnValue({ data: [] });
    createModelMutateAsync.mockReset().mockResolvedValue({});
  });

  it("makes the first decision model the organisation's decision model", async () => {
    modelsMock.mockReset().mockReturnValue({ data: [] });
    renderPage();
    const body = await createThroughWizard();
    expect(body.capability).toBe("decision");
    expect(body.usedForDecisions).toBe(true);
  });

  it("leaves an existing decision model in place", async () => {
    modelsMock.mockReset().mockReturnValue({ data: [model({ usedForDecisions: true })] });
    renderPage();
    const body = await createThroughWizard();
    expect(body.capability).toBe("decision");
    expect(body.usedForDecisions).toBeUndefined();
  });
});

describe("chat pickers", () => {
  it("never list a decision model", () => {
    const models = [model({ id: "d1" }), model({ id: "c1", capability: "chat" })];
    expect(isDecisionModel(models[0])).toBe(true);
    expect(chatModels(models).map((m) => m.id)).toEqual(["c1"]);
  });
});

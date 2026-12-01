// The hire wizard offers the triggers the organisation's capas bring, as a
// group of their own: selectable once the capa's tools and a login are
// chosen, with the capa's own settings form; disabled with a hint otherwise.
import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import type { TriggerEventDTO } from "@/lib/hooks";

vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useTriggerSettingOptions: () => ({ data: undefined, isLoading: false }),
  };
});

vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return { ...actual, useAgentToolAccess: () => ({ data: [] }) };
});

import {
  CapaTriggerChoices,
  capaTriggerDraft,
  capaTriggerEvent,
  capaTriggerId,
} from "@/components/capa-trigger-choices";
import type { TriggerSettings } from "@/components/trigger-settings";

const CHAT: TriggerEventDTO = {
  source: "chat",
  type: "chat.message_received",
  label: "New message",
  labelTranslations: {},
  description: "",
  descriptionTranslations: {},
  polled: true,
  toolKey: "chat",
  editorLabel: "",
  editorLabelTranslations: {},
  sourceLabel: "Chat",
  sourceLabelTranslations: {},
  taskDefault: "Read the new message and answer it.",
  config: [
    {
      key: "channels",
      label: "Channels",
      labelTranslations: {},
      kind: "list",
      default: "",
      defaultFrom: "",
      optionsFrom: "channels",
      maxItems: 5,
    },
    {
      key: "only_mentions",
      label: "Only when mentioned",
      labelTranslations: {},
      kind: "boolean",
      default: "true",
      defaultFrom: "",
    },
  ],
};
const PUSHED: TriggerEventDTO = { ...CHAT, type: "pushed", polled: false, toolKey: null };

function Harness({
  tools,
  logins,
  pickable = ["chat"],
}: {
  tools: string[];
  logins: Record<string, string>;
  pickable?: string[];
}) {
  const [selected, setSelected] = useState("on-demand");
  const [settings, setSettings] = useState<TriggerSettings>({});
  const [task, setTask] = useState("");
  return (
    <>
      <CapaTriggerChoices
        events={[CHAT, PUSHED]}
        tools={tools}
        logins={logins}
        pickable={pickable}
        selected={selected}
        onSelect={(id, event) => {
          const draft = capaTriggerDraft(event, (en) => en, "en");
          setSelected(id);
          setSettings(draft.settings);
          setTask(draft.taskText);
        }}
        settings={settings}
        onSettings={setSettings}
        taskText={task}
        onTaskText={setTask}
      />
      <output data-testid="state">{JSON.stringify({ selected, settings, task })}</output>
    </>
  );
}

const state = () => JSON.parse(screen.getByTestId("state").textContent ?? "{}");

describe("capa triggers in the hire wizard", () => {
  it("lists them as their own group, by capa and event, polled ones only", () => {
    render(<Harness tools={["chat"]} logins={{ chat: "cred-1" }} />);

    expect(screen.getByRole("group", { name: "From your apps" })).toBeInTheDocument();
    expect(screen.getAllByRole("button")).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Chat: New message" })).toBeEnabled();
  });

  it("is disabled with a hint until the capa's tools are chosen", () => {
    render(<Harness tools={[]} logins={{}} />);

    expect(screen.getByRole("button", { name: "Chat: New message" })).toBeDisabled();
    expect(
      screen.getByText("Add the Chat tools in the Tools step to use this trigger."),
    ).toBeInTheDocument();
  });

  it("is disabled with a hint until a login is picked for the tools", () => {
    render(<Harness tools={["chat"]} logins={{}} />);

    expect(screen.getByRole("button", { name: "Chat: New message" })).toBeDisabled();
    expect(
      screen.getByText("Pick a login for Chat in the Tools step to use this trigger."),
    ).toBeInTheDocument();
  });

  it("says to add the trigger after hiring when the app's login is not picked here", () => {
    // An app that signs in through a connection of its own (OAuth, a personal
    // account) has no login to pick in the wizard: no dead "pick a login".
    render(<Harness tools={["chat"]} logins={{}} pickable={[]} />);

    expect(screen.getByRole("button", { name: "Chat: New message" })).toBeDisabled();
    expect(screen.queryByText(/Pick a login/)).toBeNull();
    expect(
      screen.getByText(
        "Chat signs in after hiring: add this trigger on the agent's page once the agent is connected.",
      ),
    ).toBeInTheDocument();
  });

  it("shows the capa's settings with defaults and the suggested task once chosen", () => {
    render(<Harness tools={["chat"]} logins={{ chat: "cred-1" }} />);

    fireEvent.click(screen.getByRole("button", { name: "Chat: New message" }));

    expect(state()).toEqual({
      selected: capaTriggerId(CHAT),
      settings: { channels: [], only_mentions: true },
      task: "Read the new message and answer it.",
    });
    // No agent yet: the channels are typed.
    const typed = screen.getByLabelText("Channels", { selector: "input" });
    fireEvent.change(typed, { target: { value: "C1" } });
    fireEvent.keyDown(typed, { key: "Enter" });
    fireEvent.click(screen.getByRole("switch", { name: "Only when mentioned" }));
    fireEvent.change(screen.getByLabelText("Task"), { target: { value: "Help them." } });

    expect(state().settings).toEqual({ channels: ["C1"], only_mentions: false });
    expect(state().task).toBe("Help them.");
  });

  it("renders nothing without a capa that brings a trigger", () => {
    const { container } = render(
      <CapaTriggerChoices
        events={[PUSHED]}
        tools={[]}
        logins={{}}
        pickable={[]}
        selected="on-demand"
        onSelect={() => {}}
        settings={{}}
        onSettings={() => {}}
        taskText=""
        onTaskText={() => {}}
      />,
    );

    expect(container).toBeEmptyDOMElement();
  });

  it("finds the event a choice names", () => {
    expect(capaTriggerEvent([CHAT, PUSHED], capaTriggerId(CHAT))).toBe(CHAT);
    expect(capaTriggerEvent([CHAT, PUSHED], "schedule")).toBeUndefined();
    expect(capaTriggerEvent(undefined, capaTriggerId(CHAT))).toBeUndefined();
  });
});

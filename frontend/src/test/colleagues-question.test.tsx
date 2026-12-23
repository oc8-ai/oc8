// A question that a colleague's turn asks in the member's chat: she cannot
// answer it, learns who can, and stops it to write on. Real hooks against a
// server that keeps state and refuses what the real one refuses.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const server = vi.hoisted(() => ({
  question: null as null | Record<string, unknown>,
  messages: [] as Record<string, unknown>[],
  posts: [] as Array<{ url: string; body: unknown }>,
  steeringRead: [] as string[],
  stopFails: false,
  /** The stop is only asked for: the run is still on its way to its end. */
  stopLingers: false,
  /** Another turn of the chat still answers, started after the one that asks. */
  second: null as null | { mayStop: boolean },
  /** Whether the server lets her stop the run that asks. */
  mayStop: true,
}));
vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  const refuse = (status: number) => {
    throw new actual.ApiError(status, "refused");
  };
  return {
    ...actual,
    api: {
      get: async (url: string) => {
        if (url === "/chat/sessions/s")
          return {
            id: "s",
            agentId: "a",
            title: "",
            createdAt: "",
            lastMessageAt: null,
            modelOverrideId: null,
            kind: "chat",
            activeRuns: [
              ...(server.question
                ? [{ runId: "r1", replyToId: "u1", state: "waiting_for_input" }]
                : []),
              ...(server.second ? [{ runId: "r2", replyToId: "u9", state: "running" }] : []),
            ],
            readOnly: false,
            pendingQuestion: server.question,
            taskId: null,
            pinnedRefs: [],
            projectId: null,
            pinned: false,
            currentLeafId: null,
          };
        if (url === "/chat/sessions/s/messages") return [...server.messages];
        if (url === "/chat/sessions/s/runs/r1")
          return {
            id: "r1",
            agentId: "a",
            state: server.question ? "waiting_for_input" : "interrupted",
            steps: 1,
            toolCalls: [],
            renderedComponents: [],
          };
        if (url === "/chat/sessions/s/runs/r2")
          return {
            id: "r2",
            agentId: "a",
            state: "running",
            steps: 1,
            toolCalls: [],
            renderedComponents: [],
          };
        const steered = /^\/runs\/(\w+)\/steering$/.exec(url);
        if (steered) server.steeringRead.push(steered[1]);
        if (url === "/runs/r2/steering")
          return {
            mayWrite: false,
            mayStop: !!server.second?.mayStop,
            acceptsInputs: false,
            inputs: [],
          };
        if (url === "/runs/r1/steering")
          return {
            mayWrite: !!server.question?.mayAnswer,
            mayStop: !!server.question && server.mayStop,
            acceptsInputs: false,
            inputs: [],
          };
        if (url === "/me") return { memberId: "me" };
        return refuse(404);
      },
      post: async (url: string, body?: unknown) => {
        server.posts.push({ url, body });
        if (url === "/runs/r1/stop") {
          if (server.stopFails) return refuse(500);
          if (server.stopLingers) return { state: "waiting_for_input", stopping: true };
          server.question = null;
          return { state: "interrupted", stopping: false };
        }
        if (url === "/chat/sessions/s/questions/c1/answer") {
          if (!server.question?.mayAnswer) return refuse(404);
          server.question = null;
          return { runId: "r1" };
        }
        if (url === "/chat/sessions/s/messages") {
          if (server.question) return refuse(409);
          const sent = turn("u2", "me", String((body as { message: string }).message));
          server.messages.push(sent);
          return sent;
        }
        return refuse(404);
      },
      put: async () => refuse(404),
      delete: async () => refuse(404),
    },
  };
});
vi.mock("@/lib/governance-hooks", async (orig) => ({
  ...(await orig<typeof import("@/lib/governance-hooks")>()),
  useCallerCapabilities: () => null,
  useCan: () => () => true,
  useMay: () => () => false,
  useMayManageAgent: () => () => false,
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { Conversation } from "@/components/conversation";
import { LanguageProvider } from "@/lib/i18n";

function turn(id: string, author: string, content: string) {
  return {
    id,
    sessionId: "s",
    role: "user",
    content,
    runId: null,
    renderedComponents: [],
    createdAt: "2026-12-20T09:00:00Z",
    attachments: [],
    mode: null,
    contextRefs: [],
    authorMemberId: author,
    authorName: author === "me" ? null : "Ben",
    replyToId: null,
  };
}

const NOT_YOURS = "Du kannst diese Frage hier nicht beantworten.";
const IN_THE_INBOX =
  "Beantworten kann sie, wer Fragen für die Abteilung dieses Agenten beantwortet, in „Meine Arbeit“. Oder du stoppst sie und schreibst hier weiter.";
const NOBODY = "Auch sonst kann sie niemand beantworten. Stoppe sie, um hier weiterzuschreiben.";

function show() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <LanguageProvider>
      <QueryClientProvider client={qc}>
        <Conversation agentId="a" sessionId="s" onSessionChange={vi.fn()} variant="full" />
      </QueryClientProvider>
    </LanguageProvider>,
  );
}

const composer = () => screen.getByRole("textbox", { name: /Nachricht/ });
async function write(text: string) {
  fireEvent.change(composer(), { target: { value: text } });
  await act(async () => {
    fireEvent.keyDown(composer(), { key: "Enter" });
  });
}
const urls = () => server.posts.map((p) => p.url);

beforeEach(() => {
  window.localStorage.clear();
  window.localStorage.setItem("oc8-lang", "de");
  server.posts = [];
  server.stopFails = false;
  server.stopLingers = false;
  server.steeringRead = [];
  server.second = null;
  server.mayStop = true;
  server.messages = [turn("u1", "ben", "Buch das bitte.")];
  server.question = {
    clarificationId: "c1",
    runId: "r1",
    text: "Welches Konto?",
    questions: [],
    contentHidden: false,
    mayAnswer: false,
    answeredInInbox: true,
  };
});
afterEach(() => window.localStorage.clear());

describe("a question a colleague's turn asks", () => {
  it("shows the question, that she cannot answer it, and who can", async () => {
    show();
    expect(await screen.findByText(NOT_YOURS)).toBeInTheDocument();
    expect(screen.getByText("Welches Konto?")).toBeInTheDocument();
    expect(screen.getByText(IN_THE_INBOX)).toBeInTheDocument();
    expect(screen.queryByPlaceholderText(/Oder frei antworten/)).toBeNull();
    expect(screen.queryByText(/Wird als Antwort gesendet/)).toBeNull();
  });

  it("names nobody where nobody else is asked", async () => {
    server.question!.answeredInInbox = false;
    show();
    expect(await screen.findByText(NOBODY)).toBeInTheDocument();
    expect(screen.queryByText(IN_THE_INBOX)).toBeNull();
  });

  it("keeps a question she may not see to itself", async () => {
    Object.assign(server.question!, { text: "", contentHidden: true });
    show();
    expect(await screen.findByText(NOT_YOURS)).toBeInTheDocument();
    expect(screen.getByText("Dieser Inhalt ist für dich nicht freigegeben.")).toBeInTheDocument();
  });

  it("sends nothing the server refuses, and keeps what she typed", async () => {
    show();
    await screen.findByText(NOT_YOURS);
    await write("das Hauptkonto");
    expect(server.posts).toEqual([]);
    expect(composer()).toHaveValue("das Hauptkonto");
  });

  it("lets her stop it and write on, also after she left and came back", async () => {
    const first = show();
    await screen.findByText(NOT_YOURS);
    first.unmount();
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Frage stoppen" }));
    await waitFor(() => expect(screen.queryByText(NOT_YOURS)).toBeNull());
    expect(urls()).toEqual(["/runs/r1/stop"]);
    await write("Lass gut sein.");
    await waitFor(() => expect(urls()).toEqual(["/runs/r1/stop", "/chat/sessions/s/messages"]));
  });

  it("says so when the stop did not work, and keeps the way out", async () => {
    server.stopFails = true;
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Frage stoppen" }));
    expect(await screen.findByText(/wurde nicht gestoppt/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Frage stoppen" })).toBeEnabled();
  });

  it("gives no reason, as the server names none", async () => {
    show();
    await screen.findByText(NOT_YOURS);
    expect(screen.queryByText(/jemand anderes geschrieben/)).toBeNull();
    expect(screen.queryByRole("region", { name: /jemand anderen/ })).toBeNull();
  });

  describe("while another answer runs too", () => {
    beforeEach(() => {
      server.messages.push(turn("u9", "me", "Und die Mahnung?"));
    });

    it("stops the question's run when that is the one she may stop", async () => {
      server.second = { mayStop: false };
      show();
      fireEvent.click(await screen.findByRole("button", { name: "Frage stoppen" }));
      await waitFor(() => expect(screen.queryByText(NOT_YOURS)).toBeNull());
      expect(urls()).toEqual(["/runs/r1/stop"]);
    });

    it("offers no stop that only the other run would take", async () => {
      server.second = { mayStop: true };
      server.mayStop = false;
      show();
      await screen.findByText(NOT_YOURS);
      await waitFor(() => expect(server.steeringRead).toContain("r1"));
      await act(async () => void (await new Promise((done) => setTimeout(done, 20))));
      expect(screen.queryByRole("button", { name: "Frage stoppen" })).toBeNull();
    });

    it("asks once: a stop on its way is not offered again", async () => {
      server.second = { mayStop: true };
      server.stopLingers = true;
      show();
      fireEvent.click(await screen.findByRole("button", { name: "Frage stoppen" }));
      await waitFor(() =>
        expect(screen.queryByRole("button", { name: "Frage stoppen" })).toBeNull(),
      );
      expect(screen.getByText(NOT_YOURS)).toBeInTheDocument();
      expect(urls()).toEqual(["/runs/r1/stop"]);
    });

    it("counts the composer's own stop, which stops both", async () => {
      server.second = { mayStop: true };
      server.stopLingers = true;
      show();
      await screen.findByRole("button", { name: "Frage stoppen" });
      fireEvent.click(screen.getByRole("button", { name: "Antwort stoppen" }));
      await waitFor(() =>
        expect(screen.queryByRole("button", { name: "Frage stoppen" })).toBeNull(),
      );
      expect(urls()).toContain("/runs/r1/stop");
    });
  });

  it("leaves her own question hers to answer", async () => {
    server.question!.mayAnswer = true;
    show();
    expect(await screen.findByPlaceholderText(/Oder frei antworten/)).toBeInTheDocument();
    expect(screen.queryByText(NOT_YOURS)).toBeNull();
    await write("das Hauptkonto");
    await waitFor(() =>
      expect(server.posts).toEqual([
        { url: "/chat/sessions/s/questions/c1/answer", body: { text: "das Hauptkonto" } },
      ]),
    );
  });
});

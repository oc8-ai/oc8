// An audio file in the chat is transcribed in the background (spec
// 2026-12-08 voice input, goal 5): its chip says "Transcribing…" while that
// runs, polls the file's status (at most every 2 s) until it is done, and
// shows the reason when it failed.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const upload = vi.hoisted(() => vi.fn());
const status = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  uploadChatAttachment: upload,
  fetchAttachmentStatus: status,
}));
vi.mock("@/lib/chat-commands", async (orig) => ({
  ...(await orig<typeof import("@/lib/chat-commands")>()),
  useChatModes: () => ({ data: [] }),
}));
vi.mock("@/lib/governance-hooks", () => ({
  useCallerCapabilities: () => null,
  useCan: () => () => true,
}));
vi.mock("@/lib/conversation-api", async (orig) => ({
  ...(await orig<typeof import("@/lib/conversation-api")>()),
  useContextSearch: () => [],
  useSessionModels: () => ({ data: [] }),
  useSetSessionModel: () => ({ mutate: vi.fn() }),
}));

import { Composer, type ComposerProps } from "@/components/conversation/composer";
import { TranscriptionStatus } from "@/components/conversation/transcription-status";
import type { FileAttachmentDTO } from "@/lib/api";
import {
  TRANSCRIPTION_POLL_LIMIT_MS,
  TRANSCRIPTION_POLL_MS,
  transcriptionRefetchInterval,
} from "@/lib/chat-audio";

function audio(over: Partial<FileAttachmentDTO> = {}): FileAttachmentDTO {
  return {
    id: "a1",
    filename: "memo.m4a",
    contentType: "audio/x-m4a",
    sizeBytes: 3,
    isImage: false,
    createdAt: "",
    transcription: "transcribing",
    transcriptionNoteCode: null,
    transcriptionNote: null,
    ...over,
  };
}

function Harness(props: Partial<ComposerProps>) {
  const [draft, setDraft] = useState("");
  return (
    <QueryClientProvider client={new QueryClient()}>
      <Composer
        sessionId="s"
        ensureSession={async () => "s"}
        draft={draft}
        onDraftChange={setDraft}
        busy={false}
        onSend={vi.fn()}
        onStop={vi.fn()}
        modelValue={null}
        showModelPicker={false}
        {...props}
      />
    </QueryClientProvider>
  );
}

function wrap(node: React.ReactNode) {
  return <QueryClientProvider client={new QueryClient()}>{node}</QueryClientProvider>;
}

beforeEach(() => {
  upload.mockReset();
  status.mockReset();
});

describe("audio attachment chip", () => {
  it("says Transcribing… after an upload until the file is done", async () => {
    upload.mockResolvedValue(audio());
    let finish: (dto: FileAttachmentDTO) => void = () => {};
    status.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    render(<Harness />);
    const box = screen.getByRole("textbox", { name: /Message/ });
    const file = new File(["abc"], "memo.m4a", { type: "audio/x-m4a" });
    fireEvent.paste(box, { clipboardData: { files: [file], items: [] } });
    await waitFor(() => expect(screen.getByText("memo.m4a")).toBeInTheDocument());
    expect(screen.getByText("Transcribing…")).toBeInTheDocument();
    await waitFor(() => expect(status).toHaveBeenCalledWith("a1"));

    finish(audio({ transcription: "done" }));
    await waitFor(() => expect(screen.queryByText("Transcribing…")).not.toBeInTheDocument());
    expect(screen.getByText("memo.m4a")).toBeInTheDocument();
  });

  it("polls at most every two seconds", () => {
    expect(TRANSCRIPTION_POLL_MS).toBeGreaterThanOrEqual(2_000);
  });

  it("stops polling on an error and once the file is done", () => {
    expect(transcriptionRefetchInterval({ status: "pending", data: undefined })).toBe(
      TRANSCRIPTION_POLL_MS,
    );
    expect(transcriptionRefetchInterval({ status: "success", data: audio() })).toBe(
      TRANSCRIPTION_POLL_MS,
    );
    expect(
      transcriptionRefetchInterval({ status: "success", data: audio({ transcription: "done" }) }),
    ).toBe(false);
    expect(transcriptionRefetchInterval({ status: "error", data: undefined })).toBe(false);
    expect(transcriptionRefetchInterval({ status: "error", data: audio() })).toBe(false);
  });

  it("gives up polling after ten minutes", () => {
    expect(TRANSCRIPTION_POLL_LIMIT_MS).toBe(10 * 60_000);
    const state = { status: "success" as const, data: audio() };
    expect(transcriptionRefetchInterval(state, { since: 0, now: 9 * 60_000 })).toBe(
      TRANSCRIPTION_POLL_MS,
    );
    expect(transcriptionRefetchInterval(state, { since: 0, now: 10 * 60_000 })).toBe(false);
  });

  it("says to reload later once it stopped asking", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      status.mockResolvedValue(audio());
      render(wrap(<TranscriptionStatus attachment={audio()} />));
      expect(screen.getByText("Transcribing…")).toBeInTheDocument();
      await waitFor(() => expect(status).toHaveBeenCalled());

      await act(async () => {
        await vi.advanceTimersByTimeAsync(TRANSCRIPTION_POLL_LIMIT_MS + 5_000);
      });
      expect(screen.getByText(/Still transcribing — reload later/)).toBeInTheDocument();
      const calls = status.mock.calls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
      });
      expect(status.mock.calls.length).toBe(calls);
    } finally {
      vi.useRealTimers();
    }
  });

  it("asks no more after the status cannot be fetched", async () => {
    status.mockRejectedValue(new Error("offline"));
    render(wrap(<TranscriptionStatus attachment={audio()} />));
    await waitFor(() => expect(status).toHaveBeenCalled());
    const calls = status.mock.calls.length;
    await new Promise((r) => setTimeout(r, 50));
    expect(status.mock.calls.length).toBe(calls);
  });

  it("shows why a file has no transcript", () => {
    render(
      wrap(
        <TranscriptionStatus
          attachment={audio({
            transcription: "failed",
            transcriptionNoteCode: "quota",
            transcriptionNote: "This file is longer than the transcription minutes left for today.",
          })}
        />,
      ),
    );
    expect(screen.getByText(/longer than the transcription minutes left for today/)).toBeVisible();
    expect(status).not.toHaveBeenCalled();
  });

  it("says a recording with a secret had its transcript not kept", () => {
    render(
      wrap(
        <TranscriptionStatus
          attachment={audio({
            transcription: "failed",
            transcriptionNoteCode: "secret",
            transcriptionNote: "server sentence",
          })}
        />,
      ),
    );
    expect(
      screen.getByText("This recording contains a secret, so its transcript was not kept."),
    ).toBeVisible();
  });

  it("falls back to the server's sentence for a reason it does not know", () => {
    render(
      wrap(
        <TranscriptionStatus
          attachment={audio({
            transcription: "failed",
            transcriptionNoteCode: "something_new",
            transcriptionNote: "A reason from a newer server.",
          })}
        />,
      ),
    );
    expect(screen.getByText("A reason from a newer server.")).toBeVisible();
  });

  it("says nothing for a transcribed file or a document", () => {
    const { container } = render(
      wrap(
        <>
          <TranscriptionStatus attachment={audio({ transcription: "done" })} />
          <TranscriptionStatus
            attachment={audio({ contentType: "text/plain", transcription: null })}
          />
        </>,
      ),
    );
    expect(container).toBeEmptyDOMElement();
    expect(status).not.toHaveBeenCalled();
  });
});

// Voice in the chat (spec 2026-11-27 §5.4, §9): dictation in the composer
// and reading an answer aloud. MediaRecorder, getUserMedia and Audio are
// stubbed; the two speech routes are stubbed at `@/lib/api`.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const audioApi = vi.hoisted(() => ({
  capabilities: { speechToText: true, textToSpeech: true, textToSpeechLocal: false },
  transcribe: vi.fn(),
  speech: vi.fn(),
  upload: vi.fn(),
}));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }));

vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      get: vi.fn(async (path: string) => {
        if (path === "/chat/audio/capabilities") return audioApi.capabilities;
        throw new Error(`unexpected GET ${path}`);
      }),
    },
    transcribeChatAudio: audioApi.transcribe,
    fetchAnswerSpeech: audioApi.speech,
    uploadChatAttachment: audioApi.upload,
  };
});
vi.mock("sonner", () => ({ toast }));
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
  useTurnRun: () => ({ data: undefined }),
  useMessageFeedback: () => ({ mutate: vi.fn() }),
}));

import { ApiError, logoutDev } from "@/lib/api";
import { AssistantTurn } from "@/components/conversation/assistant-turn";
import { Composer, type ComposerProps } from "@/components/conversation/composer";
import type { ChatMessageDTO } from "@/lib/hooks-chat";

// ---- browser stubs ---------------------------------------------------------

class FakeRecorder {
  static instances: FakeRecorder[] = [];
  static isTypeSupported = vi.fn((type: string) => type === "audio/webm;codecs=opus");
  /** What the next recording holds. */
  static nextData: BlobPart = "voice";
  state: "inactive" | "recording" = "inactive";
  ondataavailable: ((event: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  constructor(
    public stream: MediaStream,
    public options: MediaRecorderOptions,
  ) {
    FakeRecorder.instances.push(this);
  }
  start = vi.fn(() => {
    this.state = "recording";
  });
  stop = vi.fn(() => {
    if (this.state === "inactive") return;
    this.state = "inactive";
    this.ondataavailable?.({
      data: new Blob([FakeRecorder.nextData], { type: this.options.mimeType }),
    });
    this.onstop?.();
  });
}

const SILENT_PREFIX = "data:audio/wav;base64,";

class FakeAudio {
  static instances: FakeAudio[] = [];
  /** Rejects the next play of a fetched answer with NotAllowedError. */
  static refuseNext = false;
  /** The next fetched answer cannot be decoded: `error` fires, then play rejects. */
  static brokenNext = false;
  src = "";
  paused = true;
  onended: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor() {
    FakeAudio.instances.push(this);
  }
  play = vi.fn(async () => {
    if (FakeAudio.refuseNext && !this.src.startsWith(SILENT_PREFIX)) {
      FakeAudio.refuseNext = false;
      throw new DOMException("not allowed", "NotAllowedError");
    }
    if (FakeAudio.brokenNext && !this.src.startsWith(SILENT_PREFIX)) {
      FakeAudio.brokenNext = false;
      this.onerror?.();
      throw new DOMException("no supported source", "NotSupportedError");
    }
    this.paused = false;
  });
  pause = vi.fn(() => {
    this.paused = true;
  });
}

class FakeAudioContext {
  static instances: FakeAudioContext[] = [];
  /** The sample value every analyser read fills its buffer with. */
  static level = 0;
  state: "running" | "closed" = "running";
  source = { connect: vi.fn(), disconnect: vi.fn() };
  analyser = {
    fftSize: 0,
    disconnect: vi.fn(),
    getFloatTimeDomainData: vi.fn((buffer: Float32Array) => buffer.fill(FakeAudioContext.level)),
  };
  constructor() {
    FakeAudioContext.instances.push(this);
  }
  close = vi.fn(async () => {
    this.state = "closed";
  });
  resume = vi.fn(async () => undefined);
  createMediaStreamSource = vi.fn(() => this.source);
  createAnalyser = vi.fn(() => this.analyser);
}

const canvasContext = {
  clearRect: vi.fn(),
  beginPath: vi.fn(),
  arc: vi.fn(),
  rect: vi.fn(),
  fill: vi.fn(),
  closePath: vi.fn(),
  setTransform: vi.fn(),
  fillStyle: "",
};

let getContext: ReturnType<typeof vi.spyOn>;

/** `prefers-reduced-motion: reduce` for the next render. */
let reducedMotion = false;
/** `pointer: coarse` (a touch screen) for the next render. */
let coarsePointer = false;

const track = { stop: vi.fn() };
const getUserMedia = vi.fn();

beforeEach(() => {
  FakeRecorder.instances = [];
  FakeRecorder.nextData = "voice";
  FakeRecorder.isTypeSupported.mockReset();
  FakeRecorder.isTypeSupported.mockImplementation(
    (type: string) => type === "audio/webm;codecs=opus",
  );
  FakeAudio.instances = [];
  FakeAudio.refuseNext = false;
  FakeAudio.brokenNext = false;
  track.stop.mockReset();
  getUserMedia.mockReset().mockResolvedValue({ getTracks: () => [track] });
  vi.stubGlobal("MediaRecorder", FakeRecorder);
  vi.stubGlobal("Audio", FakeAudio);
  FakeAudioContext.instances = [];
  FakeAudioContext.level = 0;
  vi.stubGlobal("AudioContext", FakeAudioContext);
  reducedMotion = false;
  coarsePointer = false;
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches:
      (reducedMotion && query.includes("prefers-reduced-motion: reduce")) ||
      (coarsePointer && query.includes("pointer: coarse")),
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
  getContext = vi
    .spyOn(HTMLCanvasElement.prototype, "getContext")
    .mockReturnValue(canvasContext as unknown as RenderingContext);
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia },
  });
  URL.createObjectURL = vi.fn(() => "blob:speech");
  URL.revokeObjectURL = vi.fn();
  audioApi.capabilities = { speechToText: true, textToSpeech: true, textToSpeechLocal: false };
  audioApi.transcribe.mockReset().mockResolvedValue({ text: "dictated" });
  audioApi.speech.mockReset().mockResolvedValue(new Blob(["mp3"], { type: "audio/mpeg" }));
  audioApi.upload.mockReset().mockResolvedValue({
    id: "f1",
    filename: "notes.txt",
    contentType: "text/plain",
    sizeBytes: 5,
    isImage: false,
    createdAt: "2026-12-08T09:00:00Z",
  });
  toast.error.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  getContext.mockRestore();
});

// ---- composer --------------------------------------------------------------

function ComposerHarness(props: Partial<ComposerProps> & { initial?: string }) {
  const { initial = "", ...rest } = props;
  const [draft, setDraft] = useState(initial);
  return (
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <Composer
        sessionId="s1"
        ensureSession={async () => "s1"}
        draft={draft}
        onDraftChange={setDraft}
        busy={false}
        onSend={vi.fn()}
        onStop={vi.fn()}
        modelValue={null}
        showModelPicker={false}
        {...rest}
      />
    </QueryClientProvider>
  );
}

/** A new chat whose `ensureSession` makes "fresh" and shows it, as the page does. */
function NewChatHarness({
  ensure,
  onSend,
}: {
  ensure: () => void;
  onSend?: ComposerProps["onSend"];
}) {
  const [sessionId, setSessionId] = useState<string | null>(null);
  return (
    <ComposerHarness
      {...(onSend ? { onSend } : {})}
      sessionId={sessionId}
      ensureSession={async () => {
        ensure();
        setSessionId("fresh");
        return "fresh";
      }}
    />
  );
}

async function micButton() {
  return screen.findByRole("button", { name: "Dictate a message" });
}

async function startRecording() {
  const before = FakeRecorder.instances.length;
  fireEvent.click(await micButton());
  await waitFor(() => expect(FakeRecorder.instances).toHaveLength(before + 1));
  await screen.findByRole("group", { name: "Recording" });
  return FakeRecorder.instances[before];
}

/** ■: stop, and the words go into the box. */
function stopRecording() {
  fireEvent.click(screen.getByRole("button", { name: "Stop and insert the text" }));
}

function bar() {
  return screen.getByRole("group", { name: "Recording" });
}

function box() {
  return screen.getByRole("textbox", { name: /Message/ }) as HTMLTextAreaElement;
}

describe("dictation", () => {
  it("shows no mic when speech to text is not configured", async () => {
    audioApi.capabilities = { speechToText: false, textToSpeech: false, textToSpeechLocal: false };
    render(<ComposerHarness />);
    // Let the capabilities query settle before asserting the absence.
    await act(async () => {});
    await waitFor(() => expect(box()).toBeVisible());
    expect(screen.queryByRole("button", { name: "Dictate a message" })).not.toBeInTheDocument();
  });

  it("shows no mic when the browser offers no microphone", async () => {
    Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: undefined });
    render(<ComposerHarness />);
    await act(async () => {});
    await waitFor(() => expect(box()).toBeVisible());
    expect(screen.queryByRole("button", { name: "Dictate a message" })).not.toBeInTheDocument();
  });

  it("records at 16 kbit/s, transcribes and inserts the text at the caret without sending", async () => {
    const onSend = vi.fn();
    render(<ComposerHarness initial="Hello world" onSend={onSend} />);
    box().setSelectionRange(5, 5);
    const recorder = await startRecording();
    expect(getUserMedia).toHaveBeenCalledWith({ audio: true });
    expect(recorder.options).toEqual({
      mimeType: "audio/webm;codecs=opus",
      audioBitsPerSecond: 16000,
    });
    expect(screen.getByRole("status")).toHaveTextContent("Recording 0:00");
    expect(screen.getByText("0:00")).toBeInTheDocument();

    stopRecording();
    await waitFor(() => expect(box().value).toBe("Hello dictated world"));
    expect(audioApi.transcribe).toHaveBeenCalledTimes(1);
    const [sessionId, blob] = audioApi.transcribe.mock.calls[0];
    expect(sessionId).toBe("s1");
    expect((blob as Blob).type).toBe("audio/webm;codecs=opus");
    expect(track.stop).toHaveBeenCalled();
    expect(onSend).not.toHaveBeenCalled();
  });

  it("prefers ogg over mp4 when webm is not supported", async () => {
    FakeRecorder.isTypeSupported.mockImplementation(
      (type: string) => type === "audio/ogg;codecs=opus" || type === "audio/mp4",
    );
    render(<ComposerHarness />);
    const recorder = await startRecording();
    expect(recorder.options.mimeType).toBe("audio/ogg;codecs=opus");
  });

  it("falls back to mp4 when neither webm nor ogg is supported", async () => {
    FakeRecorder.isTypeSupported.mockImplementation((type: string) => type === "audio/mp4");
    render(<ComposerHarness />);
    const recorder = await startRecording();
    expect(recorder.options.mimeType).toBe("audio/mp4");
  });

  it("creates the chat only for the upload, as the first send does, and keeps the words", async () => {
    const ensure = vi.fn();
    render(<NewChatHarness ensure={ensure} />);
    await startRecording();
    expect(ensure).not.toHaveBeenCalled();
    stopRecording();
    await waitFor(() => expect(box().value).toBe("dictated"));
    expect(ensure).toHaveBeenCalledTimes(1);
    expect(audioApi.transcribe.mock.calls[0][0]).toBe("fresh");
  });

  it("drops a recording when another chat opens while it records (new chat)", async () => {
    const ensureSession = vi.fn(async () => "fresh");
    const view = render(<ComposerHarness sessionId={null} ensureSession={ensureSession} />);
    const recorder = await startRecording();
    view.rerender(<ComposerHarness sessionId="other" ensureSession={ensureSession} />);
    await waitFor(() => expect(recorder.stop).toHaveBeenCalled());
    expect(track.stop).toHaveBeenCalled();
    expect(await micButton()).toBeEnabled();
    expect(screen.queryByRole("group", { name: "Recording" })).not.toBeInTheDocument();
    await act(async () => {});
    expect(ensureSession).not.toHaveBeenCalled();
    expect(audioApi.transcribe).not.toHaveBeenCalled();
    expect(box().value).toBe("");
  });

  it("does not carry a later recording into the chat an earlier dictation made", async () => {
    // The first dictation in a new chat makes "fresh"; the page stays on a
    // new chat. A second recording there, and then "fresh" is opened.
    const ensureSession = vi.fn(async () => "fresh");
    const view = render(<ComposerHarness sessionId={null} ensureSession={ensureSession} />);
    await startRecording();
    stopRecording();
    await waitFor(() => expect(box().value).toBe("dictated"));
    const second = await startRecording();
    view.rerender(<ComposerHarness sessionId="fresh" ensureSession={ensureSession} />);
    await waitFor(() => expect(second.stop).toHaveBeenCalled());
    await act(async () => {});
    expect(audioApi.transcribe).toHaveBeenCalledTimes(1);
  });

  it("drops the transcript when the chat switches while it is transcribed", async () => {
    let finish: (value: { text: string }) => void = () => undefined;
    audioApi.transcribe.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    const view = render(<ComposerHarness sessionId="s1" />);
    await startRecording();
    stopRecording();
    await waitFor(() => expect(audioApi.transcribe).toHaveBeenCalled());
    view.rerender(<ComposerHarness sessionId="s2" />);
    await act(async () => finish({ text: "dictated" }));
    expect(box().value).toBe("");
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("stops and frees the microphone when the composer goes away", async () => {
    const view = render(<ComposerHarness />);
    const recorder = await startRecording();
    view.unmount();
    expect(recorder.stop).toHaveBeenCalled();
    expect(track.stop).toHaveBeenCalled();
    await act(async () => {});
    expect(audioApi.transcribe).not.toHaveBeenCalled();
  });

  it("refuses a recording over 25 MB before making a chat or uploading", async () => {
    FakeRecorder.nextData = new Uint8Array(25 * 1024 * 1024 + 1);
    const ensureSession = vi.fn(async () => "fresh");
    render(<ComposerHarness sessionId={null} ensureSession={ensureSession} />);
    await startRecording();
    stopRecording();
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "This recording is larger than 25 MB. Try a shorter one.",
      ),
    );
    expect(ensureSession).not.toHaveBeenCalled();
    expect(audioApi.transcribe).not.toHaveBeenCalled();
  });

  it("says so when nothing was recognized, and inserts nothing", async () => {
    audioApi.transcribe.mockResolvedValue({ text: "  " });
    render(<ComposerHarness initial="Hi" />);
    await startRecording();
    stopRecording();
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("No speech was recognized."));
    expect(box().value).toBe("Hi");
  });

  it("says so when the microphone is refused", async () => {
    getUserMedia.mockRejectedValue(new DOMException("denied", "NotAllowedError"));
    render(<ComposerHarness />);
    fireEvent.click(await micButton());
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Microphone access was denied."));
    expect(FakeRecorder.instances).toHaveLength(0);
    expect(await micButton()).toBeEnabled();
    expect(screen.queryByRole("group", { name: "Recording" })).not.toBeInTheDocument();
  });

  it("shows the server's reason when the daily allowance is used up", async () => {
    audioApi.transcribe.mockRejectedValue(
      new ApiError("today's dictation allowance is used up", 429),
    );
    render(<ComposerHarness />);
    await startRecording();
    stopRecording();
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith("today's dictation allowance is used up"),
    );
  });

  // Ten fake minutes of timers: under a loaded parallel run this can pass
  // the 5 s default.
  it("stops at 10 minutes, with a countdown from 9:30 that is announced", async () => {
    // Ten fake minutes of waveform frames (37 500 at 16 ms) say nothing about
    // the clock and only slow the test down.
    vi.stubGlobal("requestAnimationFrame", undefined);
    render(<ComposerHarness />);
    const mic = await micButton();
    vi.useFakeTimers({ shouldAdvanceTime: false });
    fireEvent.click(mic);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(FakeRecorder.instances).toHaveLength(1);
    const recorder = FakeRecorder.instances[0];

    await act(async () => {
      await vi.advanceTimersByTimeAsync(65_000);
    });
    expect(screen.getByText("1:05")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(/^Recording 1:05$/);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(9 * 60_000 + 30_000 - 65_000 + 1_000);
    });
    // 9:31 elapsed: the countdown shows what is left, and says so once.
    expect(screen.getByText(/0:29 left/)).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Recording. It stops in 30 seconds.");
    expect(recorder.stop).not.toHaveBeenCalled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(recorder.stop).toHaveBeenCalled();
    vi.useRealTimers();
    await waitFor(() => expect(audioApi.transcribe).toHaveBeenCalledTimes(1));
  }, 20_000);
});

// ---- recording bar ---------------------------------------------------------

describe("recording bar", () => {
  it("replaces the composer row while recording and gives it back afterwards", async () => {
    render(<ComposerHarness initial="Hi" />);
    box().setSelectionRange(2, 2);
    await startRecording();
    expect(bar()).toBeInTheDocument();
    // The box and its buttons are out of reach, not gone: the draft stays.
    expect(screen.queryByRole("textbox", { name: /Message/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Dictate a message" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel recording" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Stop and insert the text" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Stop and send" })).toBeEnabled();
    // Focus moves into the bar.
    expect(bar()).toContainElement(document.activeElement as HTMLElement);

    stopRecording();
    await waitFor(() => expect(box().value).toBe("Hi dictated"));
    expect(screen.queryByRole("group", { name: "Recording" })).not.toBeInTheDocument();
    await waitFor(() => expect(document.activeElement).toBe(box()));
  });

  it("✕ discards the recording: nothing is uploaded or inserted", async () => {
    const ensureSession = vi.fn(async () => "fresh");
    render(<ComposerHarness sessionId={null} ensureSession={ensureSession} initial="Hi" />);
    const recorder = await startRecording();
    fireEvent.click(screen.getByRole("button", { name: "Cancel recording" }));
    expect(recorder.stop).toHaveBeenCalled();
    expect(track.stop).toHaveBeenCalled();
    await act(async () => {});
    expect(screen.queryByRole("group", { name: "Recording" })).not.toBeInTheDocument();
    expect(ensureSession).not.toHaveBeenCalled();
    expect(audioApi.transcribe).not.toHaveBeenCalled();
    expect(box().value).toBe("Hi");
    await waitFor(() => expect(document.activeElement).toBe(box()));
  });

  it("↑ transcribes and sends at once through the composer's send", async () => {
    const onSend = vi.fn();
    render(<ComposerHarness onSend={onSend} />);
    await startRecording();
    fireEvent.click(screen.getByRole("button", { name: "Stop and send" }));
    await waitFor(() =>
      expect(onSend).toHaveBeenCalledWith({
        text: "dictated",
        attachmentIds: [],
        contextRefs: [],
      }),
    );
    expect(audioApi.transcribe).toHaveBeenCalledTimes(1);
  });

  it("↑ appends the transcript to what is already in the box, with a space", async () => {
    const onSend = vi.fn();
    render(<ComposerHarness onSend={onSend} initial="Please summarise:" />);
    await startRecording();
    fireEvent.click(screen.getByRole("button", { name: "Stop and send" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    expect(onSend.mock.calls[0][0].text).toBe("Please summarise: dictated");
    expect(box().value).toBe("Please summarise: dictated");
  });

  it("Esc cancels and Enter sends while the bar has focus", async () => {
    const onSend = vi.fn();
    render(<ComposerHarness onSend={onSend} />);
    await startRecording();
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    await act(async () => {});
    expect(screen.queryByRole("group", { name: "Recording" })).not.toBeInTheDocument();
    expect(audioApi.transcribe).not.toHaveBeenCalled();

    await startRecording();
    fireEvent.keyDown(document.activeElement!, { key: "Enter" });
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    expect(onSend.mock.calls[0][0].text).toBe("dictated");
  });

  it("draws a live waveform on a canvas, and closes the AudioContext on stop", async () => {
    render(<ComposerHarness />);
    await startRecording();
    expect(bar().querySelector("canvas")).not.toBeNull();
    expect(screen.queryByRole("meter")).not.toBeInTheDocument();
    expect(FakeAudioContext.instances).toHaveLength(1);
    const context = FakeAudioContext.instances[0];
    expect(context.source.connect).toHaveBeenCalledWith(context.analyser);
    stopRecording();
    await waitFor(() => expect(context.close).toHaveBeenCalledTimes(1));
  });

  it("closes the AudioContext when the composer goes away", async () => {
    const view = render(<ComposerHarness />);
    await startRecording();
    const context = FakeAudioContext.instances[0];
    view.unmount();
    expect(context.close).toHaveBeenCalledTimes(1);
  });

  it("shows a static level meter instead of the scrolling waveform with reduced motion", async () => {
    reducedMotion = true;
    render(<ComposerHarness />);
    await startRecording();
    expect(screen.getByRole("meter", { name: "Microphone level" })).toBeInTheDocument();
    expect(bar().querySelector("canvas")).toBeNull();
  });

  it("announces the time at most every 5 seconds", async () => {
    render(<ComposerHarness />);
    const mic = await micButton();
    vi.useFakeTimers({ shouldAdvanceTime: false });
    fireEvent.click(mic);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent(/^Recording 0:00$/);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_000);
    });
    // The clock moves; what is said does not.
    expect(screen.getByText("0:04")).toBeInTheDocument();
    expect(status).toHaveTextContent(/^Recording 0:00$/);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_250);
    });
    expect(status).toHaveTextContent(/^Recording 0:05$/);
    vi.useRealTimers();
  });

  it("disables stop and send while transcribing; ✕ still cancels and drops the text", async () => {
    let finish: (value: { text: string }) => void = () => undefined;
    audioApi.transcribe.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    const onSend = vi.fn();
    render(<ComposerHarness onSend={onSend} />);
    await startRecording();
    fireEvent.click(screen.getByRole("button", { name: "Stop and send" }));
    await waitFor(() => expect(audioApi.transcribe).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: "Stop and insert the text" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Stop and send" })).toBeDisabled();
    expect(screen.getByText("Transcribing …")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Turning your dictation into text …");
    const cancel = screen.getByRole("button", { name: "Cancel recording" });
    expect(cancel).toBeEnabled();
    fireEvent.click(cancel);
    expect(screen.queryByRole("group", { name: "Recording" })).not.toBeInTheDocument();
    await act(async () => finish({ text: "dictated" }));
    expect(onSend).not.toHaveBeenCalled();
    expect(box().value).toBe("");
  });

  it("says a transcription is already running on a busy 429, by its code", async () => {
    // As `toError` builds it from `detail: {code, message}`.
    const detail = {
      code: "transcription_in_progress",
      message: "a transcription is already running for you; try again when it is done",
    };
    audioApi.transcribe.mockRejectedValue(new ApiError(JSON.stringify(detail), 429, { detail }));
    render(<ComposerHarness />);
    await startRecording();
    stopRecording();
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "A transcription is already running. Try again in a moment.",
      ),
    );
  });

  it("keeps the server's reason for a 429 without the busy code", async () => {
    audioApi.transcribe.mockRejectedValue(
      new ApiError("a transcription is already running, says the allowance text", 429),
    );
    render(<ComposerHarness />);
    await startRecording();
    stopRecording();
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "a transcription is already running, says the allowance text",
      ),
    );
  });

  it("keeps focus in the bar while transcribing, so Esc still cancels", async () => {
    let finish: (value: { text: string }) => void = () => undefined;
    audioApi.transcribe.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    render(<ComposerHarness />);
    await startRecording();
    const stop = screen.getByRole("button", { name: "Stop and insert the text" });
    stop.focus();
    fireEvent.click(stop);
    await waitFor(() => expect(stop).toBeDisabled());
    expect(document.activeElement).toBe(bar());
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    expect(screen.queryByRole("group", { name: "Recording" })).not.toBeInTheDocument();
    await act(async () => finish({ text: "dictated" }));
    expect(box().value).toBe("");
  });

  it("↑ in a new chat makes the chat once and sends once", async () => {
    const ensure = vi.fn();
    const onSend = vi.fn();
    render(<NewChatHarness ensure={ensure} onSend={onSend} />);
    await startRecording();
    fireEvent.click(screen.getByRole("button", { name: "Stop and send" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    expect(ensure).toHaveBeenCalledTimes(1);
    expect(audioApi.transcribe.mock.calls[0][0]).toBe("fresh");
    expect(onSend.mock.calls[0][0].text).toBe("dictated");
  });

  it("↑ sends the attachment chips along, and waits while one uploads", async () => {
    let uploaded: (value: unknown) => void = () => undefined;
    audioApi.upload.mockReturnValue(new Promise((resolve) => (uploaded = resolve)));
    const onSend = vi.fn();
    const view = render(<ComposerHarness onSend={onSend} />);
    const input = view.container.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(input, {
      target: { files: [new File(["notes"], "notes.txt", { type: "text/plain" })] },
    });
    await screen.findByText("Uploading …");
    await startRecording();
    expect(screen.getByRole("button", { name: "Stop and send" })).toBeDisabled();
    await act(async () =>
      uploaded({
        id: "f1",
        filename: "notes.txt",
        contentType: "text/plain",
        sizeBytes: 5,
        isImage: false,
        createdAt: "2026-12-08T09:00:00Z",
      }),
    );
    expect(screen.getByText("notes.txt")).toBeInTheDocument();
    const send = screen.getByRole("button", { name: "Stop and send" });
    expect(send).toBeEnabled();
    fireEvent.click(send);
    await waitFor(() =>
      expect(onSend).toHaveBeenCalledWith({
        text: "dictated",
        attachmentIds: ["f1"],
        contextRefs: [],
      }),
    );
  });

  it("does not bring up the keyboard after a voice send on a touch screen", async () => {
    coarsePointer = true;
    const onSend = vi.fn();
    render(<ComposerHarness onSend={onSend} />);
    await startRecording();
    fireEvent.click(screen.getByRole("button", { name: "Stop and send" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.queryByRole("group", { name: "Recording" })).not.toBeInTheDocument(),
    );
    await act(async () => {});
    expect(document.activeElement).not.toBe(box());
  });

  it("says transcription is unavailable on a 503", async () => {
    audioApi.transcribe.mockRejectedValue(new ApiError("speech slots unreachable", 503));
    render(<ComposerHarness />);
    await startRecording();
    stopRecording();
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "Transcription isn't available right now. Try again in a moment.",
      ),
    );
  });
});

// ---- read aloud ------------------------------------------------------------

const answer: ChatMessageDTO = {
  id: "a1",
  sessionId: "s1",
  role: "assistant",
  content: "The answer.",
  runId: null,
  renderedComponents: [],
  createdAt: "2026-11-27T09:00:00Z",
  attachments: [],
  mode: null,
  contextRefs: [],
  authorMemberId: null,
  authorName: null,
  replyToId: "u1",
  restricted: false,
};

function Turn({ message = answer }: { message?: ChatMessageDTO }) {
  return (
    <AssistantTurn
      sessionId="s1"
      turn={{
        kind: "assistant",
        key: message.id,
        replyToId: "u1",
        variants: [message],
        liveRunId: null,
      }}
    />
  );
}

function wrap(ui: React.ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

async function speaker() {
  return screen.findByRole("button", { name: "Read aloud" });
}

/** The element the reading plays on (the first one made). */
function element() {
  return FakeAudio.instances[0];
}

describe("read aloud", () => {
  it("shows no speaker when text to speech is not configured", async () => {
    audioApi.capabilities = { speechToText: false, textToSpeech: false, textToSpeechLocal: false };
    wrap(<Turn />);
    await screen.findByRole("button", { name: "Copy answer" });
    await act(async () => {});
    expect(screen.queryByRole("button", { name: "Read aloud" })).not.toBeInTheDocument();
  });

  it("unlocks the element in the tap, then plays the fetched answer on it and toggles", async () => {
    let deliver: (blob: Blob) => void = () => undefined;
    audioApi.speech.mockReturnValue(new Promise<Blob>((resolve) => (deliver = resolve)));
    wrap(<Turn />);
    const button = await speaker();
    fireEvent.click(button);
    // Made and started inside the click, before the audio has arrived.
    expect(FakeAudio.instances).toHaveLength(1);
    expect(element().src.startsWith(SILENT_PREFIX)).toBe(true);
    expect(element().play).toHaveBeenCalledTimes(1);
    expect(button).toHaveAttribute("aria-pressed", "true");
    expect(audioApi.speech).toHaveBeenCalledWith("s1", "a1", expect.any(AbortSignal));

    await act(async () => deliver(new Blob(["mp3"], { type: "audio/mpeg" })));
    expect(FakeAudio.instances).toHaveLength(1);
    expect(element().src).toBe("blob:speech");
    expect(element().play).toHaveBeenCalledTimes(2);
    expect(button).toHaveAccessibleName("Read aloud");

    fireEvent.click(button);
    expect(element().pause).toHaveBeenCalled();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:speech");
    expect(button).toHaveAttribute("aria-pressed", "false");
  });

  it("asks for a second tap when the browser blocks playback, without fetching again", async () => {
    FakeAudio.refuseNext = true;
    wrap(<Turn />);
    const button = await speaker();
    fireEvent.click(button);
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Tap again to play."));
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(URL.revokeObjectURL).not.toHaveBeenCalled();

    fireEvent.click(button);
    expect(audioApi.speech).toHaveBeenCalledTimes(1);
    const second = FakeAudio.instances[1];
    expect(second.src).toBe("blob:speech");
    expect(second.play).toHaveBeenCalled();
    await waitFor(() => expect(button).toHaveAttribute("aria-pressed", "true"));
  });

  it("goes back to the speaker when the reading ends", async () => {
    wrap(<Turn />);
    const button = await speaker();
    fireEvent.click(button);
    await waitFor(() => expect(element().src).toBe("blob:speech"));
    act(() => element().onended?.());
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:speech");
  });

  it("resets when the audio cannot be played", async () => {
    wrap(<Turn />);
    const button = await speaker();
    fireEvent.click(button);
    await waitFor(() => expect(button).toHaveAttribute("aria-pressed", "true"));
    await waitFor(() => expect(element().src).toBe("blob:speech"));
    act(() => element().onerror?.());
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:speech");
  });

  it("says so when the fetched audio cannot be decoded", async () => {
    FakeAudio.brokenNext = true;
    wrap(<Turn />);
    const button = await speaker();
    fireEvent.click(button);
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith("The answer could not be read aloud. Try again."),
    );
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:speech");
  });

  it("stops and frees the reading on sign-out", async () => {
    wrap(<Turn />);
    const button = await speaker();
    fireEvent.click(button);
    await waitFor(() => expect(element().src).toBe("blob:speech"));
    act(() => logoutDev());
    expect(element().pause).toHaveBeenCalled();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:speech");
    expect(button).toHaveAttribute("aria-pressed", "false");
  });

  it("plays one answer at a time", async () => {
    wrap(
      <>
        <Turn message={{ ...answer, id: "a1" }} />
        <Turn message={{ ...answer, id: "a2" }} />
      </>,
    );
    const [first, second] = await screen.findAllByRole("button", { name: "Read aloud" });
    fireEvent.click(first);
    await waitFor(() => expect(first).toHaveAttribute("aria-pressed", "true"));
    fireEvent.click(second);
    expect(FakeAudio.instances).toHaveLength(2);
    expect(FakeAudio.instances[0].pause).toHaveBeenCalled();
    expect(first).toHaveAttribute("aria-pressed", "false");
    expect(second).toHaveAttribute("aria-pressed", "true");
  });

  it("stops when the answer leaves the page (chat switch)", async () => {
    const view = wrap(<Turn />);
    fireEvent.click(await speaker());
    await waitFor(() => expect(element().src).toBe("blob:speech"));
    view.unmount();
    expect(element().pause).toHaveBeenCalled();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:speech");
  });

  it("keeps reading in one view when another view of the same answer closes (dock)", async () => {
    const chat = wrap(<Turn />);
    const dock = wrap(<Turn />);
    const [inChat] = await screen.findAllByRole("button", { name: "Read aloud" });
    fireEvent.click(inChat);
    await waitFor(() => expect(element().src).toBe("blob:speech"));
    dock.unmount();
    expect(element().pause).not.toHaveBeenCalled();
    expect(inChat).toHaveAttribute("aria-pressed", "true");
    chat.unmount();
  });

  it("is disabled with a reason on a restricted answer when the speech model is not local", async () => {
    wrap(<Turn message={{ ...answer, restricted: true }} />);
    const button = await speaker();
    expect(button).toBeDisabled();
    expect(button).toHaveAccessibleDescription(
      "Read aloud is not available for restricted answers with this speech model.",
    );
  });

  it("treats an answer without a restriction flag as restricted", async () => {
    const { restricted: _drop, ...unknown } = answer;
    void _drop;
    wrap(<Turn message={unknown as ChatMessageDTO} />);
    expect(await speaker()).toBeDisabled();
  });

  it("reads a restricted answer with a local speech model", async () => {
    audioApi.capabilities = { speechToText: false, textToSpeech: true, textToSpeechLocal: true };
    wrap(<Turn message={{ ...answer, restricted: true }} />);
    const button = await speaker();
    await waitFor(() => expect(button).toBeEnabled());
  });

  it("shows the server's reason for a refused reading", async () => {
    audioApi.speech.mockRejectedValue(
      new ApiError("this answer is too long to read aloud (at most 20000 characters)", 409),
    );
    wrap(<Turn />);
    const button = await speaker();
    fireEvent.click(button);
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "this answer is too long to read aloud (at most 20000 characters)",
      ),
    );
    expect(button).toHaveAttribute("aria-pressed", "false");
  });

  it("says a generic sentence for a provider failure", async () => {
    audioApi.speech.mockRejectedValue(new ApiError("ReadTimeout", 502));
    wrap(<Turn />);
    fireEvent.click(await speaker());
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith("The answer could not be read aloud. Try again."),
    );
  });
});

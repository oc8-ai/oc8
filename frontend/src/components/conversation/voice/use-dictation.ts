// One dictation (spec 2026-11-27 §5.4, 2026-12-08 goal 6): record, then
// either the words go into the message box for the person to read over (■)
// or they are sent at once (↑). Available only when the tenant has a
// dictation model and this browser can record.
import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { ApiError, transcribeChatAudio } from "@/lib/api";
import {
  MAX_DICTATION_BYTES,
  speechErrorCode,
  speechRefusal,
  useChatAudioCapabilities,
} from "@/lib/chat-audio";
import { useT } from "@/lib/i18n";

import { MicrophoneDenied, recordingSupported, useRecorder } from "./recorder";

export type DictationPhase = "idle" | "starting" | "recording" | "transcribing";

export interface Dictation {
  /** The tenant has a dictation model and the browser can record. */
  available: boolean;
  phase: DictationPhase;
  /** When the recording started (Date.now()); null while none runs. */
  startedAt: number | null;
  /** The microphone while it records. */
  stream: MediaStream | null;
  begin: () => Promise<void>;
  /** Stops and transcribes: into the box (`insert`) or sent at once (`send`). */
  finish: (intent: "insert" | "send") => void;
  /** Stops without uploading; while transcribing, the text is dropped. */
  discard: () => void;
}

type Translate = (en: string, de?: string) => string;

/** Why a dictation did not become text, in the person's language. */
function dictationFailure(error: unknown, t: Translate): string {
  // One transcription per member at a time; the server's 429 for a used-up
  // allowance carries its own sentence and is kept below.
  if (speechErrorCode(error) === "transcription_in_progress") {
    return t(
      "A transcription is already running. Try again in a moment.",
      "Es läuft schon eine Transkription. Versuch es gleich noch einmal.",
    );
  }
  if (error instanceof ApiError) {
    if (error.status === 503) {
      return t(
        "Transcription isn't available right now. Try again in a moment.",
        "Die Transkription ist gerade nicht verfügbar. Versuch es gleich noch einmal.",
      );
    }
  }
  return (
    speechRefusal(error) ??
    t(
      "Your dictation could not be turned into text. Try again.",
      "Dein Diktat konnte nicht in Text umgewandelt werden. Versuch es noch einmal.",
    )
  );
}

export function useDictation({
  sessionId,
  ensureSession,
  onTranscript,
  onSendTranscript,
  enabled = true,
}: {
  sessionId: string | null;
  /** A new chat has no session yet: made the way the first send makes it,
   *  and only once the recording has to be uploaded. */
  ensureSession: () => Promise<string>;
  /** The words, to put where the caret is. */
  onTranscript: (text: string) => void;
  /** The words, to send at once with whatever the box already holds. */
  onSendTranscript: (text: string) => void;
  /** Off for a read-only composer: no capabilities are asked for. */
  enabled?: boolean;
}): Dictation {
  const t = useT();
  const capabilities = useChatAudioCapabilities(enabled);
  const [transcribing, setTranscribing] = useState(false);
  // Bumped when the chat changes or the person cancels: a recording or
  // transcript from before is dropped.
  const generation = useRef(0);
  // While `ensureSession` runs for this dictation: the one session change
  // that is not a chat switch is the chat it creates.
  const creating = useRef(false);
  // The session it created, which the page may switch to only afterwards.
  const created = useRef<string | null>(null);
  // What the stop that is under way is for; the 10-minute cap inserts.
  const intent = useRef<"insert" | "send">("insert");
  // Read when the transcript arrives, so it goes to the composer as it is
  // then (its draft, attachments and send state), not as it was at the stop.
  const handlers = useRef({ onTranscript, onSendTranscript });
  useEffect(() => {
    handlers.current = { onTranscript, onSendTranscript };
  });
  const recorder = useRecorder((recording) => void transcribe(recording));
  const { cancel } = recorder;

  const discard = useCallback(() => {
    generation.current += 1;
    setTranscribing(false);
    cancel();
  }, [cancel]);

  const previous = useRef(sessionId);
  useEffect(() => {
    const before = previous.current;
    previous.current = sessionId;
    if (before === sessionId) return;
    if (before === null && (creating.current || sessionId === created.current)) return;
    // Any other change is another chat: stop, and keep nothing for it.
    created.current = null;
    discard();
  }, [sessionId, discard]);

  // A transcript that arrives after the composer went away goes nowhere.
  useEffect(
    () => () => {
      generation.current += 1;
    },
    [],
  );

  async function transcribe(recording: Blob) {
    const mine = generation.current;
    const sending = intent.current === "send";
    if (recording.size > MAX_DICTATION_BYTES) {
      const mb = Math.round(MAX_DICTATION_BYTES / (1024 * 1024));
      toast.error(
        t(
          `This recording is larger than ${mb} MB. Try a shorter one.`,
          `Diese Aufnahme ist größer als ${mb} MB. Versuch eine kürzere.`,
        ),
      );
      return;
    }
    setTranscribing(true);
    try {
      let target = sessionId;
      if (target === null) {
        creating.current = true;
        try {
          target = await ensureSession();
          created.current = target;
        } finally {
          creating.current = false;
        }
        // Switched to another chat while this one was being made.
        const shown = previous.current;
        if (mine !== generation.current || (shown !== null && shown !== target)) return;
      }
      const { text } = await transcribeChatAudio(target, recording);
      if (mine !== generation.current) return;
      const words = text.trim();
      if (!words) {
        toast.error(t("No speech was recognized.", "Es wurde keine Sprache erkannt."));
      } else if (sending) {
        handlers.current.onSendTranscript(words);
      } else {
        handlers.current.onTranscript(words);
      }
    } catch (error) {
      if (mine !== generation.current) return;
      toast.error(dictationFailure(error, t));
    } finally {
      if (mine === generation.current) setTranscribing(false);
    }
  }

  async function begin() {
    // A chat an earlier dictation made is no longer this recording's own.
    created.current = null;
    intent.current = "insert";
    try {
      await recorder.start();
    } catch (error) {
      toast.error(
        error instanceof MicrophoneDenied
          ? t("Microphone access was denied.", "Der Mikrofonzugriff wurde verweigert.")
          : t("No microphone could be used.", "Es konnte kein Mikrofon verwendet werden."),
      );
    }
  }

  function finish(how: "insert" | "send") {
    intent.current = how;
    recorder.stop();
  }

  return {
    available: enabled && capabilities.speechToText && recordingSupported(),
    phase: transcribing ? "transcribing" : recorder.phase,
    startedAt: recorder.startedAt,
    stream: recorder.stream,
    begin,
    finish,
    discard,
  };
}

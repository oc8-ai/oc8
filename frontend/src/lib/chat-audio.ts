// Voice in the chat (spec 2026-11-27 §5.4, §9): which voice buttons the chat
// shows (GET /chat/audio/capabilities). All false when the tenant has no
// speech model or the member's daily allowance is 0. The two speech calls
// themselves are `transcribeChatAudio` / `fetchAnswerSpeech` in lib/api.ts.
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { ApiError, api, fetchAttachmentStatus, type FileAttachmentDTO } from "@/lib/api";

export interface ChatAudioCapabilitiesDTO {
  speechToText: boolean;
  textToSpeech: boolean;
  /** The read-aloud model is local, so a restricted answer may be read. */
  textToSpeechLocal: boolean;
}

const NONE: ChatAudioCapabilitiesDTO = {
  speechToText: false,
  textToSpeech: false,
  textToSpeechLocal: false,
};

/** Until it is known (or when it cannot be fetched), no voice button shows. */
export function useChatAudioCapabilities(enabled = true): ChatAudioCapabilitiesDTO {
  const { data } = useQuery({
    queryKey: ["chat", "audio", "capabilities"] as const,
    queryFn: () => api.get<ChatAudioCapabilitiesDTO>("/chat/audio/capabilities"),
    enabled,
    staleTime: 60_000,
  });
  return data ?? NONE;
}

/** The server's cap on one recording (413 above it); checked before upload. */
export const MAX_DICTATION_BYTES = 25 * 1024 * 1024;

/** A typed refusal's `detail: {code, message}` from the error's body, else null. */
function typedDetail(error: ApiError): { code: string; message: string } | null {
  const detail = (error.body as { detail?: { code?: unknown; message?: unknown } } | undefined)
    ?.detail;
  return detail && typeof detail.code === "string" && typeof detail.message === "string"
    ? { code: detail.code, message: detail.message }
    : null;
}

/** The code of a typed speech refusal (`transcription_in_progress`), else null. */
export function speechErrorCode(error: unknown): string | null {
  return error instanceof ApiError ? (typedDetail(error)?.code ?? null) : null;
}

/** The server's own reason, for the refusals where it is the useful one
 *  (too long, too large, allowance used up); null for anything else. */
export function speechRefusal(error: unknown): string | null {
  if (!(error instanceof ApiError) || ![409, 413, 429].includes(error.status)) return null;
  return typedDetail(error)?.message ?? error.message;
}

/** How often an audio file's chip asks whether its transcript is done. */
export const TRANSCRIPTION_POLL_MS = 2_000;

/** How long a chip keeps asking. A job lost to a crash or to Redis is failed
 *  by the server's housekeeping after an hour; the chip stops well before
 *  that and says to reload later instead of asking for ever. */
export const TRANSCRIPTION_POLL_LIMIT_MS = 10 * 60_000;

/** When to ask again: every `TRANSCRIPTION_POLL_MS` while the file is (or
 *  may still be) transcribing; never after an error, so a file that is gone
 *  or a server that refuses is not asked for ever, and never once
 *  `TRANSCRIPTION_POLL_LIMIT_MS` has passed `since` the chip began asking. */
export function transcriptionRefetchInterval(
  state: {
    status: "pending" | "error" | "success";
    data: FileAttachmentDTO | undefined;
  },
  window?: { since: number; now: number },
): number | false {
  if (state.status === "error") return false;
  if (window && window.now - window.since >= TRANSCRIPTION_POLL_LIMIT_MS) return false;
  return !state.data || state.data.transcription === "transcribing" ? TRANSCRIPTION_POLL_MS : false;
}

export interface AttachmentTranscription {
  /** The attachment as it is now. */
  current: FileAttachmentDTO;
  /** Still transcribing when the chip stopped asking: reload later. */
  stalled: boolean;
}

/** The attachment as it is now: while its audio is being transcribed, its
 *  status is polled (the ingest pushes nothing over the realtime bus) until
 *  it is done or failed, for at most `TRANSCRIPTION_POLL_LIMIT_MS`. Any
 *  other file is returned as it is. */
export function useAttachmentTranscription(attachment: FileAttachmentDTO): AttachmentTranscription {
  const polling = attachment.transcription === "transcribing";
  const [since] = useState(() => Date.now());
  const [expired, setExpired] = useState(false);
  useEffect(() => {
    if (!polling) return;
    const timer = setTimeout(
      () => setExpired(true),
      Math.max(0, since + TRANSCRIPTION_POLL_LIMIT_MS - Date.now()),
    );
    return () => clearTimeout(timer);
  }, [polling, since]);
  const { data } = useQuery({
    queryKey: ["files", attachment.id, "status"] as const,
    queryFn: () => fetchAttachmentStatus(attachment.id),
    enabled: polling && !expired,
    refetchInterval: (query) =>
      transcriptionRefetchInterval(query.state, { since, now: Date.now() }),
  });
  const current = data ?? attachment;
  return { current, stalled: expired && current.transcription === "transcribing" };
}

type Translate = (en: string, de?: string) => string;

/** Why an audio file has no transcript, in the person's language; the
 *  server's own sentence for a reason this build does not know. */
export function transcriptionNoteText(
  t: Translate,
  code: string | null | undefined,
  fallback: string | null | undefined,
): string {
  switch (code) {
    case "no_speech":
      return t(
        "No speech was recognised in this file.",
        "In dieser Datei wurde keine Sprache erkannt.",
      );
    case "no_model":
      return t(
        "No speech model is set up, so audio files can't be transcribed.",
        "Es ist kein Sprachmodell eingerichtet, darum können Audiodateien nicht transkribiert werden.",
      );
    case "unavailable":
      return t(
        "Transcription isn't available right now.",
        "Die Transkription ist gerade nicht verfügbar.",
      );
    case "quota":
      return t(
        "This file is longer than the transcription minutes left for today; they renew at midnight.",
        "Diese Datei ist länger als deine restlichen Transkriptionsminuten für heute; sie erneuern sich um Mitternacht.",
      );
    case "in_progress":
      return t(
        "Another transcription of yours was still running. Upload the file again.",
        "Eine andere Transkription von dir lief noch. Lade die Datei noch einmal hoch.",
      );
    case "too_large":
      return t(
        "This file is too large to transcribe.",
        "Diese Datei ist zu groß zum Transkribieren.",
      );
    case "not_audio":
      return t(
        "This file isn't in an audio format that can be transcribed.",
        "Diese Datei hat kein Audioformat, das transkribiert werden kann.",
      );
    case "not_queued":
      return t(
        "This file couldn't be queued for transcription.",
        "Diese Datei konnte nicht zur Transkription eingereiht werden.",
      );
    case "secret":
      return t(
        "This recording contains a secret, so its transcript was not kept.",
        "Diese Aufnahme enthält ein Geheimnis, deshalb wurde ihre Abschrift nicht behalten.",
      );
    case "failed":
      return t(
        "Transcribing this file failed.",
        "Das Transkribieren dieser Datei ist fehlgeschlagen.",
      );
    default:
      return (
        fallback ||
        t("Transcribing this file failed.", "Das Transkribieren dieser Datei ist fehlgeschlagen.")
      );
  }
}

// An audio file's transcription on its chip (spec 2026-12-08 voice input,
// goal 5): "Transcribing…" while the background job runs, the reason when it
// failed, nothing once the transcript is there or for any other file.
import type { FileAttachmentDTO } from "@/lib/api";
import { transcriptionNoteText, useAttachmentTranscription } from "@/lib/chat-audio";
import { useT } from "@/lib/i18n";

export function TranscriptionStatus({ attachment }: { attachment: FileAttachmentDTO }) {
  const t = useT();
  const current = useAttachmentTranscription(attachment);
  if (current.transcription === "transcribing") {
    return <span className="text-muted-foreground">{t("Transcribing…", "Transkribiere…")}</span>;
  }
  if (current.transcription === "failed") {
    return (
      <span className="text-destructive">
        {transcriptionNoteText(t, current.transcriptionNoteCode, current.transcriptionNote)}
      </span>
    );
  }
  return null;
}

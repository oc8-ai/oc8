// An audio file's transcription on its chip (spec 2026-12-08 voice input,
// goal 5): "Transcribing…" while the background job runs, the reason when it
// failed, nothing once the transcript is there or for any other file. After
// ten minutes of asking it stops and says to reload later.
import type { FileAttachmentDTO } from "@/lib/api";
import { transcriptionNoteText, useAttachmentTranscription } from "@/lib/chat-audio";
import { useT } from "@/lib/i18n";

export function TranscriptionStatus({ attachment }: { attachment: FileAttachmentDTO }) {
  const t = useT();
  const { current, stalled } = useAttachmentTranscription(attachment);
  if (stalled) {
    return (
      <span className="text-muted-foreground">
        {t(
          "Still transcribing — reload later.",
          "Wird noch transkribiert — lade die Seite später neu.",
        )}
      </span>
    );
  }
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

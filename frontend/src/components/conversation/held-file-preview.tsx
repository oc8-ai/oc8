// The files a held upload would send, on its card: every file the call names
// (a reference that names no file of the run says so), its name and size,
// where they go, and up to three page images oc8 rendered from those exact
// bytes (never anything the agent made). Core-neutral: the target is the
// call's other arguments in plain words, whatever system it goes to.
import { FileText, FileWarning } from "lucide-react";
import { useEffect, useState } from "react";

import { fetchPreviewImage } from "@/lib/api";
import type { Approval, HeldFile } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** The most page images a card shows of one file. */
export const MAX_PREVIEWS = 3;

type T = ReturnType<typeof useT>;

export function fileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** Why a file has no preview, in the reader's language when oc8 knows the
 *  reason; otherwise the server's own words. */
export function previewNoteText(note: string, t: T): string {
  const known: Record<string, string> = {
    "Previews are switched off.": t("Previews are switched off.", "Vorschauen sind abgeschaltet."),
    "This deployment's runtime image cannot render documents.": t(
      "This installation cannot render documents.",
      "Diese Installation kann keine Dokumente darstellen.",
    ),
    "There is no preview for this type of file.": t(
      "There is no preview for this type of file.",
      "Für diesen Dateityp gibt es keine Vorschau.",
    ),
    "Only the first 3 files get a preview.": t(
      "Only the first 3 files get a preview.",
      "Nur die ersten 3 Dateien bekommen eine Vorschau.",
    ),
    "The preview was not finished.": t(
      "The preview was not finished.",
      "Die Vorschau wurde nicht fertig.",
    ),
  };
  if (note in known) return known[note];
  if (note.startsWith("Rendering took longer"))
    return t("Rendering took too long.", "Die Darstellung hat zu lange gedauert.");
  return t("The file could not be rendered.", "Die Datei konnte nicht dargestellt werden.");
}

/** One page image, fetched with the caller's token (the route is
 *  authenticated, so a plain <img src> cannot load it). */
function PreviewImage({ id, alt, onFail }: { id: string; alt: string; onFail: () => void }) {
  const [url, setUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let revoked: string | null = null;
    let live = true;
    void fetchPreviewImage(id)
      .then((blob) => {
        if (!live) return;
        revoked = URL.createObjectURL(blob);
        setUrl(revoked);
      })
      .catch(() => {
        if (!live) return;
        setFailed(true);
        onFail();
      });
    return () => {
      live = false;
      if (revoked) URL.revokeObjectURL(revoked);
    };
    // `onFail` is a fresh closure each render; the fetch depends on the id only.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);
  if (failed) return null;
  return url ? (
    <img
      src={url}
      alt={alt}
      className="h-28 w-auto max-w-[12rem] rounded-md border border-border bg-background object-contain"
    />
  ) : (
    <div
      aria-hidden
      className="h-28 w-20 animate-pulse rounded-md border border-border bg-muted/40"
    />
  );
}

function Unavailable({ note }: { note: string | null }) {
  const t = useT();
  return (
    <p className="mt-2 text-muted-foreground">
      {t("Preview not available", "Vorschau nicht verfügbar")}
      {note ? ` — ${previewNoteText(note, t)}` : ""}
    </p>
  );
}

function OneFile({ file }: { file: HeldFile }) {
  const t = useT();
  const [failures, setFailures] = useState<Set<string>>(new Set());
  if (!file.resolved) {
    return (
      <div className="flex items-start gap-2">
        <FileWarning className="mt-0.5 size-4 shrink-0 text-status-warning" aria-hidden />
        <div className="min-w-0 flex-1">
          <p className="font-medium text-foreground">
            {t("File not resolved", "Datei nicht zugeordnet")}
          </p>
          <p className="break-all font-mono text-muted-foreground">{file.reference}</p>
        </div>
      </div>
    );
  }
  const shown = (file.previews ?? []).slice(0, MAX_PREVIEWS);
  const allFailed = shown.length > 0 && shown.every((id) => failures.has(id));
  return (
    <div>
      <div className="flex items-start gap-2">
        <FileText className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden />
        <div className="min-w-0 flex-1">
          <p className="break-all font-medium text-foreground">{file.name}</p>
          <p className="text-muted-foreground">{fileSize(file.size)}</p>
        </div>
      </div>
      {shown.length > 0 && !allFailed ? (
        <div className="mt-2 flex flex-wrap gap-2">
          {shown.map((id, i) => (
            <PreviewImage
              key={id}
              id={id}
              alt={`${t("Page", "Seite")} ${i + 1} · ${file.name}`}
              onFail={() => setFailures((prev) => new Set(prev).add(id))}
            />
          ))}
        </div>
      ) : file.previews == null ? (
        <p className="mt-2 text-muted-foreground">
          {t("Preparing a preview …", "Vorschau wird erstellt …")}
        </p>
      ) : (
        <Unavailable note={allFailed ? null : file.previewNote} />
      )}
    </div>
  );
}

export function HeldFilePreview({ approval }: { approval: Approval }) {
  const t = useT();
  const files = approval.heldFiles ?? [];
  if (files.length === 0) return null;
  return (
    <div
      className="mt-3 space-y-3 rounded-lg border border-border bg-background px-3 py-2 text-xs"
      aria-label={t("Files to upload", "Hochzuladende Dateien")}
    >
      {files.map((file, i) => (
        <OneFile key={file.fileId ?? `ref-${i}`} file={file} />
      ))}
      {approval.heldTarget && (
        <p className="break-all text-muted-foreground">
          {t("Target", "Ziel")}: {approval.heldTarget}
        </p>
      )}
    </div>
  );
}

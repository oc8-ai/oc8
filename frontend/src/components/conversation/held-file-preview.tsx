// The file a held upload would send, on its card: name, size, where it goes,
// and up to three page images oc8 rendered from those exact bytes (never
// anything the agent made). Core-neutral: the target is the call's other
// arguments in plain words, whatever system it goes to.
import { FileText } from "lucide-react";
import { useEffect, useState } from "react";

import { fetchPreviewImage } from "@/lib/api";
import type { Approval } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** The most page images a card shows. */
export const MAX_PREVIEWS = 3;

export function fileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** One page image, fetched with the caller's token (the route is
 *  authenticated, so a plain <img src> cannot load it). */
function PreviewImage({ id, alt }: { id: string; alt: string }) {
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
      .catch(() => live && setFailed(true));
    return () => {
      live = false;
      if (revoked) URL.revokeObjectURL(revoked);
    };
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

export function HeldFilePreview({ approval }: { approval: Approval }) {
  const t = useT();
  const file = approval.heldFile;
  if (!file) return null;
  const previews = approval.previews;
  const shown = (previews ?? []).slice(0, MAX_PREVIEWS);
  return (
    <div
      className="mt-3 rounded-lg border border-border bg-background px-3 py-2 text-xs"
      aria-label={t("File to upload", "Hochzuladende Datei")}
    >
      <div className="flex items-start gap-2">
        <FileText className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden />
        <div className="min-w-0 flex-1">
          <p className="break-all font-medium text-foreground">{file.name}</p>
          <p className="text-muted-foreground">{fileSize(file.size)}</p>
          {file.target && (
            <p className="break-all text-muted-foreground">
              {t("Target", "Ziel")}: {file.target}
            </p>
          )}
        </div>
      </div>
      {shown.length > 0 ? (
        <div className="mt-2 flex flex-wrap gap-2">
          {shown.map((id, i) => (
            <PreviewImage key={id} id={id} alt={`${t("Page", "Seite")} ${i + 1} · ${file.name}`} />
          ))}
        </div>
      ) : previews == null ? (
        <p className="mt-2 text-muted-foreground">
          {t("Preparing a preview …", "Vorschau wird erstellt …")}
        </p>
      ) : (
        <p className="mt-2 text-muted-foreground" title={approval.previewNote ?? undefined}>
          {t("Preview not available", "Vorschau nicht verfügbar")}
        </p>
      )}
    </div>
  );
}

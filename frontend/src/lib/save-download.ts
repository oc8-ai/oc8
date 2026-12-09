// Hand a file fetched with the token (a batch's or a for-each stage's table)
// to the browser as a save.

import type { BatchDownload } from "@/lib/api";

export function saveDownload({ blob, filename }: BatchDownload) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

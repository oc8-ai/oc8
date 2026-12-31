import type { ReactNode } from "react";

export function isHttpUrl(url: string | null | undefined): url is string {
  return !!url && (url.startsWith("http://") || url.startsWith("https://"));
}

/** A link out to a record in a connected system. Only http(s) reaches here:
 *  the server already refuses anything else, and this is the second guard
 *  against a `javascript:` URI in an `href`. */
export function RecordLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="mr-3 mt-2 inline-flex items-center gap-1.5 text-xs text-primary underline-offset-2 hover:underline"
    >
      {children}
    </a>
  );
}

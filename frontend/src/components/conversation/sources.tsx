import { BookOpen, Database, ExternalLink, Globe, type LucideIcon } from "lucide-react";

import type { ChatSourceDTO } from "@/lib/hooks-chat";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

function host(url: string): string {
  try {
    return new URL(url).hostname;
  } catch {
    return url;
  }
}

/** Only an http(s) address becomes a link; anything else (javascript:,
 *  data:, a bare word) stays plain text. */
function isWebLink(url: unknown): url is string {
  if (typeof url !== "string") return false;
  try {
    const { protocol } = new URL(url);
    return protocol === "http:" || protocol === "https:";
  } catch {
    return false;
  }
}

const ICONS: Record<string, LucideIcon> = { web: Globe, record: Database };

/** Where it is from, below its title. */
function origin({ kind, url, system, snippet }: ChatSourceDTO): string | null {
  const text = kind === "web" ? host(String(url ?? "")) : kind === "record" ? system : snippet;
  return typeof text === "string" ? text : null;
}

export function Sources({
  sources,
  highlighted,
}: {
  sources: ChatSourceDTO[];
  highlighted: number | null;
}) {
  const t = useT();
  if (sources.length === 0) return null;
  return (
    <section aria-label={t("Cited sources", "Quellen")} className="space-y-1">
      <h4 className="text-micro">
        {t(`Sources (${sources.length})`, `Quellen (${sources.length})`)}
      </h4>
      <ol className="space-y-1">
        {sources.map((s) => {
          const Icon = Object.hasOwn(ICONS, s.kind) ? ICONS[s.kind] : BookOpen;
          return (
            <li
              key={s.n}
              id={`source-${s.n}`}
              // Its number in the text leads here.
              tabIndex={-1}
              className={cn(
                "flex items-start gap-2 rounded-md px-2 py-1 text-xs outline-none",
                highlighted === s.n && "bg-muted",
              )}
            >
              <span className="font-mono text-muted-foreground">[{s.n}]</span>
              <Icon className="mt-0.5 size-3.5 shrink-0" aria-hidden />
              <span className="min-w-0 [overflow-wrap:anywhere]">
                {isWebLink(s.url) ? (
                  <a
                    href={s.url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="text-foreground hover:underline"
                  >
                    {s.title}{" "}
                    <span className="sr-only">
                      {t("(opens in a new tab)", "(öffnet in neuem Tab)")}
                    </span>
                    {(s.kind === "web" || s.kind === "record") && (
                      <ExternalLink
                        className="ml-1 inline size-3 align-baseline text-muted-foreground"
                        aria-hidden
                      />
                    )}
                  </a>
                ) : (
                  <span className="text-foreground">{s.title}</span>
                )}
                <span className="block truncate text-muted-foreground">{origin(s)}</span>
              </span>
            </li>
          );
        })}
      </ol>
    </section>
  );
}

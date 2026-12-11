// How oc8 checks a record condition, in one line per check path: the read
// action and the whole field it compares (F12: the full dotted path), read
// before the call -- never a value of the record. Shared by the rule card
// and the Copilot's proposal card.
import { useT } from "@/lib/i18n";
import type { CheckPathLine } from "@/lib/guardrail-rules";

export function CheckPaths({ paths }: { paths: readonly CheckPathLine[] }) {
  const t = useT();
  if (paths.length === 0) return null;
  return (
    <>
      {paths.map((path) => (
        <span
          key={`${path.readTool}:${path.field}`}
          className="block text-xs text-muted-foreground"
        >
          {t(
            "How oc8 checks it: reads “{field}” with {tool} before the call",
            "So prüft oc8 das: liest „{field}“ mit {tool} vor dem Aufruf",
          )
            .replace("{field}", () => path.field)
            .replace("{tool}", () => path.readToolLabel || path.readTool)}
        </span>
      ))}
    </>
  );
}

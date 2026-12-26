// What became of the thing of the company overview a run was started from. Which
// of the two may not see it, or whether it is gone, is not known here.
import type { RunDTO } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

export function RunThingNotice({ thing }: { thing: RunDTO["thing"] }) {
  const t = useT();
  if (thing !== "nothing" && thing !== "not_read") return null;
  return (
    <p role="status" className="rounded-md border border-border bg-muted/40 px-3 py-2 text-sm">
      {thing === "nothing"
        ? t(
            "The agent worked without the entry from the company overview. It only gets what both it and the person who started the run may see.",
            "Der Agent hat ohne den Eintrag aus der Firmenübersicht gearbeitet. Er bekommt nur, was er und die Person, die ihn beauftragt hat, beide sehen dürfen.",
          )
        : t(
            "The entry from the company overview could not be read at that time. The agent worked without it.",
            "Der Eintrag aus der Firmenübersicht ließ sich in dem Moment nicht lesen. Der Agent hat ohne ihn gearbeitet.",
          )}
    </p>
  );
}

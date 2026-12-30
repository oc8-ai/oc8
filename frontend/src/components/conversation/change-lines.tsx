import { Fold } from "@/components/conversation/fold";
import { ProposedRules } from "@/components/conversation/proposed-rules";
import { changeLabel, changeValue, type ChangeDTO } from "@/lib/change-lines";
import { useT } from "@/lib/i18n";

/** Longer than this, or of several lines, a text is folded. */
const SHORT = 200;

/** All that a change of Oscar's does, before somebody confirms it. `nameOf`: the name of an
 *  agent or a department the reader can see. */
export function ChangeLines({
  change,
  nameOf,
}: {
  change: ChangeDTO;
  nameOf?: (field: string, id: string) => string | undefined;
}) {
  const t = useT();
  const { lines, rules = [], removed = [], ownActions = [] } = change;
  return (
    <div className="space-y-1">
      {lines === null && (
        <p className="text-status-warning">
          {t(
            "This card cannot show you what this changes.",
            "Diese Karte kann dir nicht zeigen, was sich damit ändert.",
          )}
        </p>
      )}
      {!!lines?.length && (
        <ul className="space-y-0.5" aria-label={t("What changes", "Was sich ändert")}>
          {lines.map((line, index) => {
            const label = changeLabel(line.field, t);
            const value = nameOf?.(line.field, line.value) ?? changeValue(line, t);
            const long = value.length > SHORT || value.includes("\n");
            return (
              <li key={`${line.field}-${index}`} className="break-words">
                {long ? (
                  <Fold label={label} text={value} t={t} />
                ) : (
                  <>
                    <span className="text-muted-foreground">{label}:</span> <span>{value}</span>
                  </>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {(rules.length > 0 || removed.length > 0 || ownActions.length > 0) && (
        <ProposedRules rules={rules} removed={removed} ownActions={ownActions} />
      )}
    </div>
  );
}

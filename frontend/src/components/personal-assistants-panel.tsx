import { Link } from "@tanstack/react-router";
import { Panel } from "@/components/app-shell";
import { OscarTile } from "@/components/oscar/tile";
import { PersonalConfirmationNotice } from "@/components/personal-confirmation-notice";
import { useMay } from "@/lib/governance-hooks";
import { useAgents, useMyPersonalDepartment } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

function MyAgents({ departmentId }: { departmentId: string }) {
  const t = useT();
  const { data } = useAgents({ filters: { departmentId } });
  const items = Array.isArray(data?.items) ? data.items : [];
  if (items.length === 0) {
    return (
      <p className="mt-3 text-sm text-muted-foreground">
        {t("You have no personal assistants yet.", "Du hast noch keine persönlichen Assistenten.")}
      </p>
    );
  }
  return (
    <ul className="mt-3 space-y-1">
      {items.map((a) => (
        <li key={a.id}>
          <Link
            to="/agents/$id"
            params={{ id: a.id }}
            className="text-sm font-medium text-foreground hover:underline"
          >
            {a.name}
          </Link>
        </li>
      ))}
    </ul>
  );
}

/** Profile: Oscar, the member's own personal assistants, and the way to their
 *  personal department, where they hire one like any agent. */
export function PersonalAssistantsPanel() {
  const t = useT();
  const may = useMay();
  const allowed = may("department:own");
  const mine = useMyPersonalDepartment(allowed);
  const showsOscar = may("copilot:use");

  const { enabled, department } = (allowed && mine.data) || { enabled: false, department: null };
  // Switched off and nothing hired before: only Oscar is left.
  const showsOwn = enabled || !!department;
  if (!showsOwn && !showsOscar) return null;

  return (
    <Panel className="p-4">
      <h2 className="text-sm font-medium">
        {t("My personal assistants", "Meine persönlichen Assistenten")}
      </h2>
      {showsOscar && (
        <div className="mt-3">
          <OscarTile />
        </div>
      )}
      {department && <PersonalConfirmationNotice enabled />}
      {department && <MyAgents departmentId={department.id} />}
      {!showsOwn ? null : !enabled ? (
        <p className="mt-3 text-sm text-muted-foreground">
          {t(
            "New hires are turned off by your organisation.",
            "Neue Einstellungen sind von deiner Organisation ausgeschaltet.",
          )}
        </p>
      ) : (
        <p className="mt-3 text-sm text-muted-foreground">
          {department ? (
            <Link
              to="/departments/$id"
              params={{ id: department.id }}
              className="font-medium text-primary hover:underline"
            >
              {t("Open my personal department", "Meine persönliche Abteilung öffnen")}
            </Link>
          ) : (
            <Link to="/departments" className="font-medium text-primary hover:underline">
              {t("Open my personal department", "Meine persönliche Abteilung öffnen")}
            </Link>
          )}{" "}
          {t(
            "to hire an assistant, like any agent.",
            "und stelle dort einen Assistenten ein, wie jeden Agenten.",
          )}
        </p>
      )}
    </Panel>
  );
}

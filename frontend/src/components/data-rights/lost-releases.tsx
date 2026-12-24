// The releases a change to a connection takes away, before it is made: whose
// they are and of what (`GET /data-rights/systems/{toolKey}/releases`).
import { fill } from "@/components/connections/texts";
import { Warning } from "@/components/data-rights/states";
import type { SetupReleases } from "@/components/data-rights/use-setup-releases";
import { areaList, type LostReleases } from "@/lib/data-rights-api";
import { useT } from "@/lib/i18n";

function Holders({ releases }: { releases: LostReleases }) {
  const t = useT();
  return (
    <ul className="list-inside list-disc">
      {releases.departments.map((one) => (
        <li key={one.id}>
          {fill(t("Department {name}: {areas}", "Abteilung {name}: {areas}"), {
            name: one.name,
            areas: areaList(one.areas, t),
          })}
        </li>
      ))}
      {releases.agents.map((one) => (
        <li key={one.id}>
          {fill(t("Agent {name}: {areas}, for {who}", "Agent {name}: {areas}, für {who}"), {
            name: one.name,
            areas: areaList(one.areas, t),
            who: [
              ...one.departments.map((team) => team.name),
              ...(one.conversations ? [t("people from outside", "Personen von außen")] : []),
            ].join(", "),
          })}
        </li>
      ))}
    </ul>
  );
}

function NotChecked() {
  const t = useT();
  return (
    <p>
      {t(
        "It could not be checked whether releases are lost by this.",
        "Es ließ sich nicht prüfen, ob dadurch Freigaben verloren gehen.",
      )}
    </p>
  );
}

/** Inside the question whether to delete a connection. */
export function LostOnDelete({ lost }: { lost: LostReleases | "unknown" }) {
  const t = useT();
  return (
    <Warning>
      {lost === "unknown" ? (
        <NotChecked />
      ) : (
        <>
          <p>
            {t(
              "These releases are lost with it. They do not come back when you connect the system again:",
              "Damit gehen diese Freigaben verloren. Sie kommen nicht zurück, wenn du das System neu verbindest:",
            )}
          </p>
          <Holders releases={lost} />
        </>
      )}
    </Warning>
  );
}

export function SetupReleasesWarning({
  releases,
  renamedTo,
}: NonNullable<SetupReleases["warning"]>) {
  const t = useT();
  return (
    <Warning role="alert">
      {releases === null ? (
        <NotChecked />
      ) : (
        <>
          <p>
            {renamedTo !== null
              ? fill(
                  t(
                    "The connection is called {name} again after saving. These releases are then lost:",
                    "Die Verbindung heißt danach wieder {name}. Diese Freigaben gehen dann verloren:",
                  ),
                  { name: renamedTo },
                )
              : t(
                  "If you change the server's address or settings here, these releases are lost:",
                  "Änderst du hier Adresse oder Einstellungen des Servers, gehen diese Freigaben verloren:",
                )}
          </p>
          <Holders releases={releases} />
        </>
      )}
    </Warning>
  );
}

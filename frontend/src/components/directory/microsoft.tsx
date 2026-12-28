// How the reading of the directory from Microsoft stands, and what can be done about it.
import { useEffect, useRef, type ReactNode } from "react";
import { toast } from "sonner";

import { Warning } from "@/components/data-rights/states";
import { fill } from "@/components/connections/texts";
import { Button } from "@/components/ui/button";
import { useFocusAfterMore } from "@/components/world/load-more";
import { Note, Section } from "@/components/world/thing-parts";
import { formatCount, formatWhen } from "@/components/world/world-texts";
import { refusalCode } from "@/lib/data-rights-api";
import {
  useLookAtDirectoryAgain,
  useReadDirectoryAnew,
  useReadMicrosoft,
  type DirectorySource,
} from "@/lib/directory-api";
import { useLang, useT } from "@/lib/i18n";
import { failedText } from "./directory-texts";

/** `stopped`: it is no longer looked whether what is due was read. */
export function Microsoft({
  source,
  stopped,
  check,
}: {
  source: DirectorySource | null;
  stopped: boolean;
  /** The sentence that asks to check who is hidden. */
  check: ReactNode;
}) {
  const t = useT();
  return (
    <Section title="Microsoft">
      {source ? (
        <Reading source={source} stopped={stopped} check={check} />
      ) : (
        <p className="text-sm text-muted-foreground">
          {t(
            "Your organisation has no Microsoft login that could read the directory, or the Microsoft 365 capa is switched off. You can type the entries.",
            "Deine Organisation hat keine Microsoft-Anmeldung, die das Verzeichnis lesen könnte, oder die Capa Microsoft 365 ist ausgeschaltet. Du kannst die Einträge eintippen.",
          )}
        </p>
      )}
      <Note>
        {t(
          "Once people were read from Microsoft, the list shows them and the typed entries. Until then it shows everybody in oc8 by name, and the typed entries. Whoever uses oc8 but is missing at Microsoft has to be typed.",
          "Sind Personen aus Microsoft gelesen, zeigt die Liste diese und die eingetippten Einträge. Bis dahin zeigt sie alle in oc8 mit Namen und die eingetippten Einträge. Wer oc8 nutzt, aber bei Microsoft fehlt, muss eingetippt werden.",
        )}
      </Note>
    </Section>
  );
}

function Reading({
  source,
  stopped,
  check,
}: {
  source: DirectorySource;
  stopped: boolean;
  check: ReactNode;
}) {
  const t = useT();
  const { lang } = useLang();
  const { state, readAt, people, found } = source;
  const change = useReadMicrosoft();
  const lookAgain = useLookAtDirectoryAgain();
  const { list, leaving } = useFocusAfterMore<HTMLDivElement>();
  const busy = change.isPending || state === "reading";

  // What was read is in both lists.
  const readAnew = useReadDirectoryAnew();
  const known = `${readAt} ${people}`;
  const before = useRef(known);
  useEffect(() => {
    if (before.current === known) return;
    before.current = known;
    void readAnew();
  });

  const read = async (take: number | null) => {
    if (busy) return;
    try {
      await change.mutateAsync(take);
    } catch (error) {
      toast.error(
        refusalCode(error) === "nothing_to_accept"
          ? t(
              "This has changed meanwhile. Here you see how it is now.",
              "Das hat sich inzwischen geändert. Hier steht, wie es jetzt ist.",
            )
          : failedText(t),
      );
    }
  };

  const count = (n: number) =>
    n === 1
      ? t("1 person", "1 Person")
      : fill(t("{n} people", "{n} Personen"), { n: formatCount(n, lang) });
  // A company without anybody is not taken over.
  const asks = state === "asks" && found !== null && found > 0;
  return (
    <div ref={list} className="space-y-3 outline-none">
      {/* Always there, so that what changes in it is read out. */}
      <div role="status" className="space-y-2 text-sm">
        <State source={source} count={count} stopped={stopped} />
        {readAt && (
          <p className="text-xs text-muted-foreground">
            {fill(t("As of {time}", "Stand: {time}"), { time: formatWhen(readAt, lang) })}
          </p>
        )}
      </div>
      {/* Not only before the first one: each can bring somebody oc8 does not know. */}
      {check}
      <div className="flex flex-wrap gap-2">
        {asks && (
          <Button
            size="sm"
            aria-disabled={busy}
            className="aria-disabled:opacity-50"
            onClick={(event) => {
              leaving(event.currentTarget);
              void read(found);
            }}
          >
            {fill(t("Take over {people}", "{people} übernehmen"), { people: count(found) })}
          </Button>
        )}
        {stopped && (
          <Button
            size="sm"
            variant="outline"
            onClick={(event) => {
              leaving(event.currentTarget);
              lookAgain();
            }}
          >
            {t("Look again", "Noch einmal nachsehen")}
          </Button>
        )}
        {state !== "not_enabled" && (
          <Button
            size="sm"
            variant="outline"
            // Not `disabled`: that would take the focus away.
            aria-disabled={busy}
            className="aria-disabled:opacity-50"
            onClick={() => void read(null)}
          >
            {t("Read now", "Jetzt lesen")}
          </Button>
        )}
      </div>
    </div>
  );
}

function State({
  source: { state, readAt, people, found },
  count,
  stopped,
}: {
  source: DirectorySource;
  count: (n: number) => string;
  stopped: boolean;
}): ReactNode {
  const t = useT();
  const { lang } = useLang();
  const known = people > 0 && <p>{count(people)}</p>;
  switch (state) {
    case "waiting":
      if (stopped) {
        return (
          <>
            {known}
            <p>
              {known
                ? t(
                    "It was not read again yet, and this page has stopped looking.",
                    "Es wurde noch nicht neu gelesen, und diese Seite sieht nicht mehr nach.",
                  )
                : t(
                    "Nothing was read yet, and this page has stopped looking.",
                    "Es wurde noch nichts gelesen, und diese Seite sieht nicht mehr nach.",
                  )}
            </p>
          </>
        );
      }
      return known ? (
        <>
          {known}
          <p>{t("It is about to be read again.", "Gleich wird neu gelesen.")}</p>
        </>
      ) : (
        <p>
          {t(
            "Not read yet. It begins by itself in a moment.",
            "Noch nicht gelesen. Es beginnt gleich von selbst.",
          )}
        </p>
      );
    case "reading":
      return <p>{t("Being read …", "Wird gelesen …")}</p>;
    case "ready":
      return <p>{count(people)}</p>;
    case "failed":
      return (
        <>
          {known}
          <p>
            {t(
              "There is no answer right now. oc8 tries again by itself.",
              "Gerade kommt keine Antwort. oc8 versucht es von selbst wieder.",
            )}
          </p>
        </>
      );
    case "needs_consent":
      return (
        <>
          {known}
          <Warning>
            <p>
              {t(
                "Microsoft does not let oc8 read the directory yet. The right “User.Read.All” is missing.",
                "Microsoft lässt oc8 das Verzeichnis noch nicht lesen. Es fehlt das Recht „User.Read.All“.",
              )}
            </p>
            <p>
              {t(
                "Your Microsoft administrator grants it in the Microsoft Entra admin center: App registrations, the app for oc8, API permissions, Add a permission, Microsoft Graph, Application permissions, User.Read.All. Then click “Grant admin consent” there, and “Read now” here.",
                "Deine Microsoft-Administration erteilt es im Microsoft Entra Admin Center: App-Registrierungen, die App für oc8, API-Berechtigungen, Berechtigung hinzufügen, Microsoft Graph, Anwendungsberechtigungen, User.Read.All. Dann dort auf „Administratorzustimmung erteilen“ klicken und hier auf „Jetzt lesen“.",
              )}
            </p>
          </Warning>
        </>
      );
    case "not_enabled":
      if (readAt === null) {
        return (
          <p>
            {t(
              "Nothing was read yet: the Microsoft 365 capa is switched off.",
              "Es wurde noch nichts gelesen: Die Capa Microsoft 365 ist ausgeschaltet.",
            )}
          </p>
        );
      }
      return (
        <>
          {known}
          <p>
            {t(
              "The directory is not read any more: the Microsoft 365 capa is switched off. The list stays as it was read last.",
              "Das Verzeichnis wird nicht mehr gelesen: Die Capa Microsoft 365 ist ausgeschaltet. Die Liste bleibt, wie sie zuletzt gelesen wurde.",
            )}
          </p>
        </>
      );
    case "asks":
      if (found === 0) {
        return (
          <>
            <p>
              {fill(
                t(
                  "The last reading found nobody, {people} are known. So nothing was changed.",
                  "Das letzte Lesen hat niemanden ergeben, bekannt sind {people}. Deshalb wurde nichts geändert.",
                ),
                { people: formatCount(people, lang) },
              )}
            </p>
            <p className="text-muted-foreground">
              {t(
                "If nobody is left there, switch “Who's who” off.",
                "Ist dort niemand mehr, schalte „Wer ist wer“ aus.",
              )}
            </p>
          </>
        );
      }
      return (
        <>
          <p>
            {fill(
              t(
                "The last reading found only {found}, {people} are known. So nothing was changed.",
                "Das letzte Lesen ergab nur {found}, bekannt sind {people}. Deshalb wurde nichts geändert.",
              ),
              { found: count(found ?? 0), people: formatCount(people, lang) },
            )}
          </p>
          <p className="text-muted-foreground">
            {t(
              "If that is right, take it over: oc8 reads once more, and whoever is missing there goes from here. Typed entries stay.",
              "Stimmt das, übernimm es: oc8 liest noch einmal, und dann verschwindet hier, wer dort fehlt. Eingetippte Einträge bleiben.",
            )}
          </p>
        </>
      );
    default:
      // One that only a newer server knows.
      state satisfies never;
      return known;
  }
}

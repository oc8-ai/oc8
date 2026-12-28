// What is said after somebody pressed the button for a watch: in the dialog and on the card
// in the chat.
import { ApiError } from "@/lib/api";
import { refusalCode } from "@/lib/data-rights-api";
import { isUnclear } from "@/lib/world-map-api";
import { busyText, nothingText, problemText, silentIn, silentText } from "./world-texts";

type T = (en: string, de: string) => string;

export const madeText = (t: T) => t("oc8 is watching this now.", "oc8 beobachtet das jetzt.");

const mayBeThereText = (t: T) =>
  t(
    "An earlier try may have been saved. Look under “My watches” in the company overview.",
    "Ein früherer Versuch wurde vielleicht gespeichert. Sieh in der Firmenübersicht unter „Meine Beobachtungen“ nach.",
  );

/** What stood in the way, and what to do. Never the server's own words. `startsAgent`: only
 *  then a refusal can be about the agent. `mayBeThere`: an earlier try may have been saved,
 *  so that nobody makes a second one unawares. */
export function refusalText(
  error: unknown,
  startsAgent: boolean,
  mayBeThere: boolean,
  t: T,
): string {
  const why = reasonText(error, startsAgent, t);
  return mayBeThere && !isUnclear(error) ? `${why} ${mayBeThereText(t)}` : why;
}

function reasonText(error: unknown, startsAgent: boolean, t: T): string {
  if (isUnclear(error)) {
    return t(
      "No clear answer came back. Look under “My watches” in the company overview whether it is there before you try again.",
      "Es kam keine klare Antwort. Sieh in der Firmenübersicht unter „Meine Beobachtungen“ nach, ob sie dort steht, bevor du es noch einmal versuchst.",
    );
  }
  const code = refusalCode(error);
  if (code === "nothing_to_see") {
    const silent = silentIn(error);
    return silent.length > 0 ? `${nothingText(t)} ${silentText(silent, t)}` : nothingText(t);
  }
  if (code === "too_many_watches") {
    return t(
      "You already have as many watches as you can. End one of them first.",
      "Du hast schon so viele Beobachtungen, wie möglich sind. Beende zuerst eine davon.",
    );
  }
  if (code === "not_offered") {
    return t(
      "Something of what you chose is no longer offered. Look at your choice again.",
      "Etwas von dem, was du gewählt hast, wird nicht mehr angeboten. Sieh dir deine Auswahl noch einmal an.",
    );
  }
  if (code === "only_by_own_login") {
    return t(
      "You see this only through your own login, and no agent is started by that. Let it tell you instead.",
      "Das siehst du nur über deinen eigenen Zugang, und damit wird kein Agent gestartet. Lass dir stattdessen Bescheid geben.",
    );
  }
  if (code === "agent_not_by_itself") {
    return t(
      "This agent can only be started by a person, because of the subscription its model runs on. Choose another one.",
      "Diesen Agenten kann nur ein Mensch starten, wegen des Abos, über das sein Modell läuft. Wähle einen anderen.",
    );
  }
  const { status } = error as ApiError;
  if (status === 429) return busyText(t);
  if (startsAgent && (status === 403 || status === 404)) {
    return t(
      "You can no longer start this agent. Choose another one.",
      "Diesen Agenten kannst du nicht mehr starten. Wähle einen anderen.",
    );
  }
  return problemText(null, t);
}

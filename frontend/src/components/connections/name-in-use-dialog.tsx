import { useEffect, useRef, useState } from "react";

import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { setNameQuestion, type NameInUse } from "@/lib/confirmed-names";
import { nameUsersText } from "@/lib/failure-text";
import { useT } from "@/lib/i18n";

import { fill } from "./texts";

/** Asks whether the rules another system left behind are meant for the one
 *  being added (`withConfirmedNames`). Mounted once, for every page. */
export function NameInUseDialog() {
  const t = useT();
  const [use, setUse] = useState<NameInUse | null>(null);
  const answer = useRef<((yes: boolean) => void) | null>(null);

  const reply = (yes: boolean) => {
    answer.current?.(yes);
    answer.current = null;
    setUse(null);
  };

  useEffect(() => {
    setNameQuestion(
      (next) =>
        new Promise((resolve) => {
          answer.current?.(false);
          answer.current = resolve;
          setUse(next);
        }),
    );
    return () => {
      setNameQuestion(null);
      answer.current?.(false);
    };
  }, []);

  return (
    <AlertDialog open={use !== null} onOpenChange={(open) => !open && reply(false)}>
      {use && (
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {fill(
                t(
                  "Are the rules for “{name}” meant for this system?",
                  "Sind die Regeln für „{name}“ für dieses System gedacht?",
                ),
                { name: use.name },
              )}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {nameUsersText(use, t)}{" "}
              {t(
                "If you say yes, they apply to this system: agents may then do there what they were allowed on the old one. Only say yes if it is the same system, for example with a new address.",
                "Wenn du zustimmst, gelten sie für dieses System: Agenten dürfen dort dann, was ihnen auf dem alten erlaubt war. Stimm nur zu, wenn es dasselbe System ist, zum Beispiel mit neuer Adresse.",
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("No, cancel", "Nein, abbrechen")}</AlertDialogCancel>
            <AlertDialogAction onClick={() => reply(true)}>
              {t("Yes, use the rules", "Ja, Regeln übernehmen")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      )}
    </AlertDialog>
  );
}

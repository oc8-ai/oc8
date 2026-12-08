import { useEffect, useState } from "react";
import { CopilotAvatar } from "@/components/copilot-persona";
import { firstNameOf, pickGreeting } from "@/lib/greetings";
import { useLang } from "@/lib/i18n";

const LAST_KEY = "oc8-last-greeting";

/**
 * The empty Copilot chat: the octopus, a time-of-day title and a quiet line.
 * The pick depends on the client clock and on randomness, so the server (and
 * the first client render) draws an invisible placeholder of the same height
 * and the real greeting is chosen after mount -- no hydration mismatch, no
 * jump. The last title is remembered for the session so the next empty chat
 * says something else.
 */
export function CopilotGreeting({
  displayName,
  ready = true,
  avatarState,
}: {
  displayName?: string | null;
  /** False while the signed-in user is still loading: the pick waits, so it
   *  is made once and does not fade twice when the name arrives. */
  ready?: boolean;
  avatarState: React.ComponentProps<typeof CopilotAvatar>["state"];
}) {
  const { lang } = useLang();
  const firstName = firstNameOf(displayName);
  const [greeting, setGreeting] = useState<{ title: string; line: string } | null>(null);

  useEffect(() => {
    if (!ready) return;
    let previous: string | undefined;
    try {
      previous = window.sessionStorage.getItem(LAST_KEY) ?? undefined;
    } catch {
      /* storage blocked: repeats are harmless */
    }
    const next = pickGreeting(new Date(), {
      firstName,
      lang: lang === "de" ? "de" : "en",
      previous,
    });
    setGreeting(next);
    try {
      window.sessionStorage.setItem(LAST_KEY, next.title);
    } catch {
      /* ignore */
    }
  }, [ready, firstName, lang]);

  return (
    <div className="flex min-h-[45dvh] flex-col items-center justify-center gap-4 px-2 py-6 text-center md:min-h-0 md:pt-12">
      <CopilotAvatar state={avatarState} size={64} />
      <div
        // Re-keyed on the text so a re-pick fades in again; the placeholder
        // keeps the two lines' height so nothing moves when it fills in.
        key={greeting?.title ?? "pending"}
        className={
          greeting
            ? "animate-in fade-in slide-in-from-bottom-2 duration-300 motion-reduce:animate-none"
            : "invisible"
        }
        aria-hidden={greeting ? undefined : true}
      >
        <h2 className="font-serif text-2xl leading-8 text-foreground md:text-3xl md:leading-9">
          {greeting?.title ?? " "}
        </h2>
        <p className="mt-1 text-base leading-6 text-muted-foreground">{greeting?.line ?? " "}</p>
      </div>
    </div>
  );
}

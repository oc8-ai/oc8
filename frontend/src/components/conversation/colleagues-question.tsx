// What a colleague's turn asks in the member's chat (rulings R58, R63): the
// server says she may not answer it, so this says who can, and offers the one
// thing that is hers -- to stop it.
import { Square } from "lucide-react";

import { ContentWithheld } from "@/components/data-rights/content-withheld";
import type { PendingQuestionDTO } from "@/lib/conversation-api";
import { useT } from "@/lib/i18n";

export function ColleaguesQuestion({
  question,
  mayStop,
  stopping,
  onStop,
}: {
  question: PendingQuestionDTO;
  mayStop: boolean;
  stopping: boolean;
  onStop: () => void;
}) {
  const t = useT();
  return (
    <section
      aria-label={t("Question to somebody else", "Frage an jemand anderen")}
      className="mb-2 space-y-2 rounded-lg border border-border bg-card p-3 text-sm"
    >
      {question.contentHidden ? (
        <ContentWithheld />
      ) : question.questions.length > 0 ? (
        <ul className="space-y-1 font-medium">
          {question.questions.map((q) => (
            <li key={q.id}>{q.prompt}</li>
          ))}
        </ul>
      ) : (
        <p className="font-medium">{question.text}</p>
      )}
      <p>
        {t(
          "You can't answer this question: somebody else wrote the message it is about.",
          "Du kannst diese Frage nicht beantworten: Die Nachricht dazu hat jemand anderes geschrieben.",
        )}
      </p>
      <p className="text-xs text-muted-foreground">
        {question.answeredInInbox
          ? t(
              "Whoever answers questions for this agent's department can, in My work. Or you stop it and write on here.",
              "Beantworten kann sie, wer Fragen für die Abteilung dieses Agenten beantwortet, in „Meine Arbeit“. Oder du stoppst sie und schreibst hier weiter.",
            )
          : t(
              "Nobody else can answer it either. Stop it to write on here.",
              "Auch sonst kann sie niemand beantworten. Stoppe sie, um hier weiterzuschreiben.",
            )}
      </p>
      {mayStop && (
        <button
          type="button"
          onClick={onStop}
          disabled={stopping}
          className="inline-flex h-11 items-center gap-1.5 rounded-md border border-border px-2.5 text-xs font-medium hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50 sm:h-9"
        >
          <Square className="size-3" aria-hidden />
          {t("Stop the question", "Frage stoppen")}
        </button>
      )}
    </section>
  );
}

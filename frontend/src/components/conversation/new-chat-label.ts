import { useT } from "@/lib/i18n";

/** What a chat without a title is called. A chat is named after its first
 *  message in the background (backend `oc8.chat.titles`); until that title
 *  arrives it reads as the new chat it is. */
export function useNewChatLabel(): string {
  const t = useT();
  return t("New chat", "Neuer Chat");
}

/** What a chat is called in a list: the main conversation has a fixed name,
 *  whatever title it is stored with. */
export function useChatLabel(): (chat: { title: string; main?: boolean }) => string {
  const t = useT();
  const newChat = useNewChatLabel();
  return (chat) => (chat.main ? t("Main conversation", "Hauptgespräch") : chat.title || newChat);
}

/** What a temporary chat (spec §5.6) is called where one is started, the
 *  chip it carries while open, and when it goes away. */
export function useTemporaryChatText(): { label: string; chip: string; help: string } {
  const t = useT();
  return {
    label: t("Temporary chat", "Temporärer Chat"),
    chip: t("Temporary — not saved", "Temporär – wird nicht gespeichert"),
    help: t(
      "Deleted when you leave it, at the latest after 24 hours.",
      "Wird gelöscht, wenn du ihn verlässt, spätestens nach 24 Stunden.",
    ),
  };
}

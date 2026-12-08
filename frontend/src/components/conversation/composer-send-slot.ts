// What the composer's one send/stop slot shows. The slot is a fixed-size box
// at the row's right end, so the buttons before it (dictation, ...) keep
// their place whether the chat is idle or an answer is running; this picks
// which control is in it, and the others fade out.

export type SendSlotControl =
  /** The plain send (ArrowUp). */
  | "send"
  /** Stop the running answer. */
  | "stop"
  /** One icon that opens "Steer now" / "Send after" / Stop. */
  | "menu"
  /** The only queued send ("Send after"), no menu needed. */
  | "after"
  /** Nothing: a running answer, and a send that has no meaning. */
  | "none";

export interface SendSlotState {
  busy: boolean;
  disabled: boolean;
  /** The draft can be sent now. */
  canSend: boolean;
  /** The chat can queue a message behind the running answer. */
  canQueue: boolean;
  /** A message may go to the running answer (steer, or answer a question). */
  sendWhileBusy: boolean;
}

/** While an answer runs, Stop owns the slot until there is something to
 *  send; then the send replaces it (Stop stays one tap away in the menu
 *  where there is one, and on Esc). */
export function sendSlotControl(s: SendSlotState): SendSlotControl {
  if (!s.busy) return "send";
  if (s.disabled) return s.sendWhileBusy ? "send" : "none";
  if (!s.canSend) return "stop";
  if (s.canQueue) return s.sendWhileBusy ? "menu" : "after";
  return s.sendWhileBusy ? "send" : "stop";
}

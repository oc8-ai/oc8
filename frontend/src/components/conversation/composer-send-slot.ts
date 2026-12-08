// What the composer's one send/stop slot shows. The slot is a fixed-size box
// at the row's right end, so the buttons before it (dictation, ...) keep
// their place whether the chat is idle or an answer is running; this picks
// which control is in it, and the others fade out.

export type SendSlotControl =
  /** The plain send (ArrowUp). */
  | "send"
  /** Stop the running answer. */
  | "stop"
  /** One icon that opens the sends that apply ("Steer now", "Send after",
   *  or the plain send) and Stop. */
  | "menu"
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
 *  send; then one menu icon replaces it, and Stop is an item in that menu,
 *  so Stop is always one or two taps away (phones have no Esc). */
export function sendSlotControl(s: SendSlotState): SendSlotControl {
  if (!s.busy) return "send";
  if (s.disabled) return s.sendWhileBusy ? "send" : "none";
  if (!s.canSend) return "stop";
  return s.canQueue || s.sendWhileBusy ? "menu" : "stop";
}

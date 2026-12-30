// Why a rule, an own action or a setup step is not ✅, in plain words: the
// one map the browser words reason and failure codes with. Its German and
// English texts are the server's (`backend/src/oc8/copilot/guardrail_words.py`,
// pinned by `guardrail-words.test.ts`), plus the codes only the browser
// shows -- refusals of the setup endpoints and the reasons the server's card
// words itself. Every text goes through `t`, so other languages translate it.
//
// `reasonWords` adds the detail (an own action's `problem` at its `path`, a
// test's `failure`), as `reason_words` does on the server.

export type T = (en: string, de: string) => string;

type Words = (t: T) => string;

/** `guardrail_words.REASON_WORDS`, word for word. */
export const REASON_WORDS: Readonly<Record<string, Words>> = {
  unknown_own_action: (t) =>
    t(
      "The rule names an own action that does not exist",
      "Die Regel nennt eine eigene Aktion, die es nicht gibt",
    ),
  match_not_in_schema: (t) =>
    t(
      "The own action can never be recognised like this",
      "Die eigene Aktion kann so nie erkannt werden",
    ),
  read_tool_not_declared: (t) =>
    t(
      "The connection does not read records with this action",
      "Mit dieser Aktion liest die Verbindung keine Datensätze",
    ),
  check_path_not_declared: (t) =>
    t(
      "This is not how the connection reads the record",
      "So liest die Verbindung den Datensatz nicht",
    ),
  record_path_mismatch: (t) =>
    t(
      "The field and the record number do not come from the same record",
      "Feld und Datensatz-Nummer stammen nicht aus demselben Datensatz",
    ),
  check_path_unguarded: (t) =>
    t(
      "The rule could read a different record than the one the call is about",
      "Die Regel könnte einen anderen Datensatz lesen als den, um den es im Aufruf geht",
    ),
  read_tool_not_offered: (t) =>
    t(
      "That read action is not offered on this connection, or it does more than read",
      "Die Leseaktion gibt es bei dieser Verbindung nicht, oder sie tut mehr als lesen",
    ),
  record_scope_unsupported: (t) =>
    t(
      "A field of the record only works for exactly one action",
      "Ein Feld aus dem Datensatz geht nur bei genau einer Aktion",
    ),
  recipients_scope_unsupported: (t) =>
    t(
      "A condition on every recipient only works for exactly one action",
      "Eine Bedingung auf alle Empfänger geht nur bei genau einer Aktion",
    ),
  recipients_undeclared: (t) =>
    t(
      "This action does not declare where its recipients are: a rule that loosens for certain recipients can never apply here",
      "Bei dieser Aktion ist nicht angegeben, wo ihre Empfänger stehen: eine Regel, die für bestimmte Empfänger lockert, kann hier nie greifen",
    ),
  test_pending: (t) =>
    t(
      "Being tested … on a real record; until then it needs approval",
      "Wird getestet … an einem echten Datensatz; bis dahin braucht es eine Freigabe",
    ),
  test_failed: (t) =>
    t(
      "The test on a real record did not work",
      "Der Test an einem echten Datensatz hat nicht geklappt",
    ),
  schema_unknown: (t) =>
    t(
      "Still being checked: oc8 does not know this action's fields right now",
      "Wird noch geprüft: oc8 kennt die Felder dieser Aktion gerade nicht",
    ),
  catalog_unknown: (t) =>
    t(
      "Still being checked: oc8 does not know this connection's actions right now",
      "Wird noch geprüft: oc8 kennt die Aktionen dieser Verbindung gerade nicht",
    ),
  limit_scope_unsupported: (t) =>
    t(
      "A maximum count only works for a connection or one of its actions, not for a kind of action or an own action",
      "Eine Höchstzahl geht nur für eine Verbindung oder eine ihrer Aktionen, nicht für eine Art von Aktionen oder eine eigene Aktion",
    ),
  kind_not_of_tool: (t) =>
    t(
      "Never applies: the action is not of the kind the rule names",
      "Gilt nie: Die Aktion ist nicht von der Art, die die Regel nennt",
    ),
};

/** `guardrail_words.MATCH_PROBLEM_WORDS`; `{path}` is the match path. */
export const MATCH_PROBLEM_WORDS: Readonly<Record<string, Words>> = {
  not_declared: (t) => t("The action has no field “{path}”", "Die Aktion kennt kein Feld „{path}“"),
  through_list: (t) =>
    t(
      "“{path}” goes through a list, which oc8 cannot recognise safely",
      "„{path}“ führt durch eine Liste, das erkennt oc8 nicht sicher",
    ),
  not_an_object: (t) =>
    t(
      "“{path}” leads into a field that has no sub-fields",
      "„{path}“ führt in ein Feld, das keine Unterfelder hat",
    ),
  not_in_enum: (t) =>
    t(
      "The value for “{path}” is not one of the allowed values",
      "Der Wert für „{path}“ ist keiner der erlaubten Werte",
    ),
  wrong_type: (t) =>
    t(
      "The value for “{path}” is the wrong kind, for example text instead of a number",
      "Der Wert für „{path}“ hat die falsche Art, etwa Text statt Zahl",
    ),
  overlapping_paths: (t) =>
    t(
      "“{path}” lies under another field of the action; a call never has both",
      "„{path}“ liegt unter einem anderen Feld der Aktion; beides zugleich kommt nie vor",
    ),
};

/** `guardrail_words.TEST_FAILURE_WORDS`: why a test on a real record did
 *  not work (`test_failed`'s `failure`). */
export const TEST_FAILURE_WORDS: Readonly<Record<string, Words>> = {
  entity_from_call: (t) =>
    t(
      "the kind of record read is only known from each call: name one when you test again, e.g. account.move",
      "welche Datensatz-Art gelesen wird, steht erst im Aufruf: gib beim erneuten Testen eine an, z. B. account.move",
    ),
  incomplete: (t) =>
    t("the test did not cover every condition", "der Test hat nicht jede Bedingung geprüft"),
  no_example: (t) => t("no example record was found", "es wurde kein Beispiel-Datensatz gefunden"),
  refused: (t) => t("the connection refused the read", "die Verbindung hat das Lesen abgelehnt"),
  personal_login: (t) =>
    t(
      "the agent reads with each person's own login, so there is no single login to test with",
      "der Agent liest mit dem eigenen Login der jeweiligen Person, also gibt es keinen einen Login zum Testen",
    ),
  no_data_access: (t) =>
    t(
      "whoever started the test may not see this data in the system",
      "wer den Test gestartet hat, darf diese Daten im System nicht sehen",
    ),
  missing: (t) => t("the field is missing from the record", "das Feld fehlt im Datensatz"),
  type: (t) =>
    t(
      "the field is a different kind than the rule's",
      "das Feld hat eine andere Art als die Regel",
    ),
  ambiguous: (t) => t("the answer was not clear", "die Antwort war nicht eindeutig"),
  id_mismatch: (t) =>
    t("the answer was a different record", "die Antwort war ein anderer Datensatz"),
};

/** Codes only the browser shows: the reasons the server's card words itself,
 *  and the refusals of the setup endpoints (`record-fields`,
 *  `record-check-path`, `record-sample`, `record-value`, `retest`,
 *  `own-action`). */
export const BROWSER_WORDS: Readonly<Record<string, Words>> = {
  unknown_tool: (t) =>
    t(
      "The rule names a connection or action this agent does not have",
      "Die Regel nennt eine Verbindung oder Aktion, die dieser Agent nicht hat",
    ),
  field_not_offered: (t) =>
    t(
      "oc8 cannot check this field for this action",
      "Dieses Feld kann oc8 bei dieser Aktion nicht prüfen",
    ),
  not_understood: (t) => t("oc8 did not understand this", "oc8 hat das nicht verstanden"),
  interpreter_unavailable: (t) =>
    t(
      "Reading this is not possible right now; please try again later",
      "Das Übersetzen geht gerade nicht; bitte später noch einmal",
    ),
  invalid_example_id: (t) =>
    t(
      "The example number does not fit: a number or a text of 1 to 64 characters",
      "Die Beispiel-Nummer passt nicht: eine Zahl oder ein Text mit 1 bis 64 Zeichen",
    ),
  invalid_entity: (t) =>
    t(
      "The kind of record does not fit: a technical name such as account.move",
      "Die Datensatz-Art passt nicht: ein technischer Name wie account.move",
    ),
  too_many_reads: (t) =>
    t(
      "Too many reads just now; please try again in a minute",
      "Gerade wurde zu oft gelesen; bitte in einer Minute noch einmal",
    ),
  entity_required: (t) =>
    t(
      "Please name the kind of record, e.g. account.move",
      "Bitte die Datensatz-Art angeben, z. B. account.move",
    ),
  no_record_lookup: (t) =>
    t(
      "This connection does not say how it reads the record",
      "Diese Verbindung sagt nicht, wie sie den Datensatz liest",
    ),
  record_unusable: (t) =>
    t(
      "No matching record came back for this number",
      "Unter dieser Nummer kam kein passender Datensatz zurück",
    ),
  read_not_allowed: (t) =>
    t("The agent may not make this read on its own", "Dieses Lesen darf der Agent nicht selbst"),
  personal_login: (t) =>
    t(
      "The agent reads with each person's own login, so there is no single login to test with",
      "Der Agent liest mit dem eigenen Login der jeweiligen Person, also gibt es keinen einen Login zum Testen",
    ),
  no_data_access: (t) =>
    t("You may not see this data in the system", "Du darfst diese Daten im System nicht sehen"),
  read_failed: (t) => t("The connection did not answer", "Die Verbindung hat nicht geantwortet"),
  invalid_check_path: (t) =>
    t("The field cannot be read like this", "So lässt sich das Feld nicht lesen"),
  unknown_connection: (t) =>
    t("The agent does not have this connection", "Diese Verbindung hat der Agent nicht"),
  no_record_condition: (t) =>
    t("This rule reads no field of a record", "Diese Regel liest kein Feld aus einem Datensatz"),
};

/** A code in words (`REASON_WORDS`, then `BROWSER_WORDS`), or null. */
export function codeWords(code: string, t: T): string | null {
  const words = REASON_WORDS[code] ?? BROWSER_WORDS[code];
  return words ? words(t) : null;
}

/** A setup refusal in words (`guardrails-api.setupError`): `codeWords`,
 *  naming the wait of a `too_many_reads` when the server said how long. */
export function refusalWords(
  refusal: { code: string; retryAfter?: number } | null | undefined,
  t: T,
): string | null {
  if (!refusal) return null;
  if (refusal.code === "too_many_reads" && refusal.retryAfter !== undefined) {
    return t(
      "Too many reads, try again in {n} seconds",
      "Zu viele Leseversuche, bitte in {n} Sekunden erneut",
    ).replace("{n}", String(refusal.retryAfter));
  }
  return codeWords(refusal.code, t);
}

/** A test's failure in words (`TEST_FAILURE_WORDS`), or null. */
export function failureWords(failure: unknown, t: T): string | null {
  const words = typeof failure === "string" ? TEST_FAILURE_WORDS[failure] : undefined;
  return words ? words(t) : null;
}

/** `detail.reason` in words with what went wrong in detail, as the
 *  server's `reason_words`; null for a reason without words. */
export function reasonWords(detail: Record<string, unknown> | undefined, t: T): string | null {
  const reason = detail?.reason;
  if (typeof reason !== "string") return null;
  let said = codeWords(reason, t);
  if (said === null) return null;
  if (reason === "match_not_in_schema" && typeof detail?.problem === "string") {
    const found = MATCH_PROBLEM_WORDS[detail.problem];
    if (found) said = `${said}: ${found(t).replace("{path}", () => String(detail.path ?? ""))}`;
  }
  if (reason === "test_failed") {
    const failure = failureWords(detail?.failure, t);
    if (failure) said = `${said}: ${failure}`;
  }
  return said;
}

/** The name of a system that is gone while rules still use it (409
 *  `system_name_in_use`, `SystemNameInUse` on the server). Whoever adds another
 *  system under it may say that those rules are meant for the new one: the
 *  request is then sent again with that name in `confirmedNames`. */

export interface NameInUse {
  name: string;
  /** Those the person may see. */
  departments: string[];
  agents: string[];
  /** Those of them that are archived: restored, they have their rules again. */
  archivedDepartments: string[];
  archivedAgents: string[];
  /** There are some they may not see. */
  others: boolean;
}

const texts = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((x): x is string => typeof x === "string") : [];

export function nameInUse(error: unknown): NameInUse | null {
  const body = (error as { body?: Record<string, unknown> } | null)?.body;
  if (body?.code !== "system_name_in_use") return null;
  return {
    name: String(body.name),
    departments: texts(body.departments),
    agents: texts(body.agents),
    archivedDepartments: texts(body.archivedDepartments),
    archivedAgents: texts(body.archivedAgents),
    others: body.others === true,
  };
}

type Ask = (use: NameInUse) => Promise<boolean>;

let ask: Ask | null = null;

/** Set by the one dialog that asks (`NameInUseDialog`). */
export function setNameQuestion(question: Ask | null): void {
  ask = question;
}

/** Sends a request that may give a system its name. Refused for a name in use,
 *  the person is asked; a "no" leaves the refusal to the caller. */
export async function withConfirmedNames<T>(
  send: (confirmed: { confirmedNames?: string[] }) => Promise<T>,
): Promise<T> {
  const confirmed: string[] = [];
  for (;;) {
    try {
      return await send(confirmed.length ? { confirmedNames: [...confirmed] } : {});
    } catch (error) {
      const use = nameInUse(error);
      if (!use || !ask || confirmed.includes(use.name) || !(await ask(use))) throw error;
      confirmed.push(use.name);
    }
  }
}

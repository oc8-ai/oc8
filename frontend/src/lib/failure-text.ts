import { fill } from "@/components/connections/texts";

type T = (en: string, de: string) => string;

/** Why a system could not be connected, installed or enabled. One refusal is
 *  said in the person's language here (`SystemNameTaken` on the server: a name
 *  under which another system's data is released); the others as they came. */
export function connectFailureText(error: unknown, t: T, fallback: string): string {
  const body = (error as { body?: { code?: unknown; name?: unknown } } | null)?.body;
  if (body?.code === "system_name_taken")
    return fill(
      t(
        "Data of another system is already released under the name “{name}”. Give a server of your own another name. For a capa you have to withdraw those releases first.",
        "Unter dem Namen „{name}“ sind schon Daten eines anderen Systems freigegeben. Gib einem eigenen Server einen anderen Namen. Für eine Capa musst du diese Freigaben zuerst zurücknehmen.",
      ),
      { name: String(body.name) },
    );
  return error instanceof Error ? error.message : fallback;
}

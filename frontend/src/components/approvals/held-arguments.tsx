// The arguments of a call somebody decides, each by name and value: what is
// approved is the whole call, so nothing of it is left out or cut. A value is
// text from outside: plain, never markup or a link, and with everything in it
// that would hide or turn the reading direction to be seen (`visibleText`).
import { useLang, useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { oneVisibleLine, visibleText } from "@/lib/visible-text";

/** From here on a value scrolls in its place, and says how long it is. */
const LONG_CHARACTERS = 600;
const LONG_LINES = 14;
/** Deeper than anybody reads names within names: the rest as JSON. */
const DEEPEST = 6;

/** `reply_all` -> "Reply all". */
function inWords(name: string): string {
  const words = name.replace(/[_-]+/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** The names as shown, in their order: in words, but as they are wherever two
 *  would read the same, and a blank one so that it is seen. */
function labels(names: string[]): string[] {
  const words = names.map((name) => oneVisibleLine(inWords(name)));
  return names.map((name, i) => {
    const plain = words.filter((other) => other === words[i]).length === 1 ? words[i] : name;
    return oneVisibleLine(plain) || JSON.stringify(name);
  });
}

const isEmpty = (value: unknown) =>
  value === null ||
  value === undefined ||
  value === "" ||
  (typeof value === "object" && Object.keys(value).length === 0);

/** A list of plain values in one line, while that cannot run two together. */
function joined(value: unknown): string | null {
  if (!Array.isArray(value)) return null;
  return value.every((v) => typeof v === "number" || (typeof v === "string" && /^[^,\n]+$/.test(v)))
    ? value.join(", ")
    : null;
}

function Value({ value, depth }: { value: unknown; depth: number }) {
  const t = useT();
  const { lang } = useLang();
  if (isEmpty(value))
    return <span className="italic text-muted-foreground">{t("(empty)", "(leer)")}</span>;
  const list = joined(value);
  if (typeof value === "object" && list === null && depth < DEEPEST) {
    return (
      <Rows
        entries={Object.entries(value as object).map(([name, inner]) => [
          Array.isArray(value) ? String(Number(name) + 1) : name,
          inner,
        ])}
        depth={depth + 1}
      />
    );
  }
  const text = visibleText(
    list ??
      (typeof value === "string"
        ? value
        : typeof value === "object"
          ? JSON.stringify(value, null, 2)
          : String(value)),
  );
  const long = text.length > LONG_CHARACTERS || text.split("\n").length > LONG_LINES;
  const words = <span className="whitespace-pre-wrap [overflow-wrap:anywhere]">{text}</span>;
  if (!long) return words;
  const length = text.length.toLocaleString(lang === "de" ? "de-DE" : "en-GB");
  return (
    <>
      <span className="block font-medium text-status-warning">
        {t(
          `Long text: ${length} characters. Scroll to read all of it.`,
          `Langer Text: ${length} Zeichen. Scrolle, um alles zu lesen.`,
        )}
      </span>
      {/* Reached by keyboard too, or the rest could not be read without a mouse. */}
      <div
        tabIndex={0}
        role="group"
        aria-label={t("The whole text", "Der ganze Text")}
        className="mt-0.5 max-h-60 overflow-y-auto rounded border border-border px-2 py-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {words}
      </div>
    </>
  );
}

function Rows({ entries, depth }: { entries: [string, unknown][]; depth: number }) {
  const names = labels(entries.map(([name]) => name));
  return (
    <dl className={cn("space-y-0.5", depth > 0 && "border-l border-border pl-2")}>
      {entries.map(([name, value], i) => {
        const nested = typeof value === "object" && !isEmpty(value) && joined(value) === null;
        return (
          <div key={name} className={nested ? undefined : "flex gap-2"}>
            <dt
              className={cn(
                "text-muted-foreground [overflow-wrap:anywhere]",
                !nested && "w-24 shrink-0",
              )}
            >
              {names[i]}
            </dt>
            <dd className="min-w-0 flex-1">
              <Value value={value} depth={depth} />
            </dd>
          </div>
        );
      })}
    </dl>
  );
}

/** Every argument of `args`, by name and value. */
export function HeldArguments({ args }: { args: Record<string, unknown> }) {
  return <Rows entries={Object.entries(args)} depth={0} />;
}

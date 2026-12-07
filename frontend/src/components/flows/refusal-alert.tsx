// A publish or start refusal, as `describeFlowRefusal` reads it: the message,
// then one line per agent or stage the server named.

import type { FlowRefusal } from "@/lib/flows";

export function RefusalAlert({ refusal }: { refusal: FlowRefusal }) {
  return (
    <div
      role="alert"
      className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
    >
      <p className="font-medium">{refusal.message}</p>
      {refusal.lines.length > 0 && (
        <ul className="mt-1 list-disc space-y-0.5 pl-4">
          {refusal.lines.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

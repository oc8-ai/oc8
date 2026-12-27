// The way from the company overview to "Who's who", for who has it.
import { Link } from "@tanstack/react-router";
import { ChevronRight } from "lucide-react";

import { useHasDirectory } from "@/lib/directory-api";
import { useT } from "@/lib/i18n";
import { directoryName } from "./directory-texts";

export function DirectoryLink() {
  const t = useT();
  if (!useHasDirectory()) return null;
  return (
    <p className="mb-3 flex justify-end">
      <Link
        to="/directory"
        className="inline-flex items-center gap-1 text-sm text-primary hover:underline"
      >
        {directoryName(t)}
        <ChevronRight className="size-3.5" aria-hidden />
      </Link>
    </p>
  );
}

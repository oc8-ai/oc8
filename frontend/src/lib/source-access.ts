// What the data source page reads off a source that follows the source's own
// permissions, outside any component (kept apart for fast refresh).
import type { DataSource } from "@/lib/mock-data";

/** Whether the source holds documents its switch would show or hide. The
 *  stored document count alone is not enough (it is recounted per sync and
 *  can read 0 while chunks are live): a following source's access report
 *  counts every live document, with a list or hidden. */
export function sourceHoldsDocuments(
  source: Pick<DataSource, "docCount" | "accessReport">,
): boolean {
  const report = source.accessReport;
  return (source.docCount ?? 0) > 0 || (!!report && report.withAccess + report.hiddenTotal > 0);
}

/** Whether the edit drawer offers "Show organisation-wide documents to
 *  everyone": only while the source follows its permissions (as edited, not
 *  yet saved) and only for a connector that carries them. */
export function offersOrgWideSwitch(
  connector: { carriesAccess?: boolean } | null | undefined,
  followAccess: boolean,
): boolean {
  return !!connector?.carriesAccess && followAccess;
}

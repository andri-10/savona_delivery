/** Campus time zone: the API sends UTC ISO-8601; the UI shows Rome time. */
export const CAMPUS_TZ = "Europe/Rome";

export function formatDateTime(iso: string): string {
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: CAMPUS_TZ,
    dateStyle: "medium",
    timeStyle: "medium",
  }).format(new Date(iso));
}

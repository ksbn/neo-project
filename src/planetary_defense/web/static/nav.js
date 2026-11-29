// Where to go after signing in (ADR 0007). Pure, so it can be tested without a browser.

/** Only a path on this site: never an absolute or protocol-relative URL (no open redirect), never the login. */
export function safeNext(raw) {
  if (typeof raw !== "string" || !raw.startsWith("/") || raw.startsWith("//") || raw.startsWith("/\\")) return "/";
  if (/[\u0000-\u001f]/.test(raw) || raw.startsWith("/login.html")) return "/";
  return raw;
}

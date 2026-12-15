/** Browser helpers for root-relative artifact capabilities. No runtime imports. */
export const HTML_CSP =
  "sandbox allow-scripts; default-src 'none'; img-src data: blob:; " +
  "style-src 'unsafe-inline' data:; script-src 'unsafe-inline' 'unsafe-eval' blob:; " +
  "font-src data:; form-action 'none'; connect-src 'none'; frame-ancestors 'self'";
export const SVG_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'";
export const HTML_SANDBOX = "allow-scripts";
export const SVG_SANDBOX = "";

const NODE = /^[a-z0-9][a-z0-9_-]{0,31}$/;
const PREFIX = /^\/(?:[A-Za-z0-9_-]+\/)+$/;
const CAPABILITY = /^(img|html|file)\/([a-z0-9][a-z0-9_-]{0,31})_([0-9a-f]{32})$/;
const DEVICE = /^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$)$/i;
const DOWNLOAD_EXT = /\.(pdf|md|txt|json|csv|log)$/i;

export type ArtifactKind = "img" | "html" | "file";
export type ArtifactCapability = { kind: ArtifactKind; url: string; nodeId: string; capId: string };

export function parseArtifactUrl(
  url: string, nodeId = "local", prefix = "/api/nodes/" + nodeId + "/artifacts/",
): ArtifactCapability | null {
  if (!NODE.test(nodeId) || !PREFIX.test(prefix) || !url.startsWith(prefix) ||
      /[\x00-\x20\x7f]/.test(url)) return null;
  const match = CAPABILITY.exec(url.slice(prefix.length));
  if (!match || match[2] !== nodeId) return null;
  return { kind: match[1] as ArtifactKind, url, nodeId, capId: match[2] + "_" + match[3] };
}

export function safeDownloadFilename(raw: string): string {
  let name = (raw.split(/[\\/]/).pop() ?? "")
    .replace(/[<>:"|?*\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069\uD800-\uDFFF]/gu, "_")
    .trim().replace(/[ .]+$/, "");
  const extension = DOWNLOAD_EXT.exec(name)?.[0] ?? "";
  name = (extension ? name.slice(0, -extension.length) : name).replace(/[ .]+$/, "");
  if (!name || !extension) return "artifact";
  if (DEVICE.test(name.split(".", 1)[0].trimEnd())) name = "_" + name;
  let stem = "";
  const encoder = new TextEncoder();
  const byteBudget = 255 - extension.length;
  for (const char of name) {
    if ((stem + char + extension).length > 160 || encoder.encode(stem + char).length > byteBudget) break;
    stem += char;
  }
  return (stem.replace(/[ .]+$/, "") || "artifact") + extension;
}

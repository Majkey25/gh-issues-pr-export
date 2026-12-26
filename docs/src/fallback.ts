import JSZip from "jszip";
import { exportFiles } from "./archive.ts";
import type { ExportData } from "./export.ts";

export async function fallbackZip(data: ExportData, includeRaw: boolean, now = new Date()) {
  const zip = new JSZip();
  for (const [path, content] of exportFiles(data, includeRaw, now)) {
    zip.file(path, content);
  }
  // JSZip also creates parent folders. Use the same timestamp as the Rust archive.
  zip.forEach((_, entry) => { entry.date = now; });
  return zip.generateAsync({ type: "blob", compression: "DEFLATE", compressionOptions: { level: 6 } });
}

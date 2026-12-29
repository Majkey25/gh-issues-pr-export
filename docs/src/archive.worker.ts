import init from "../archive/target/pkg/export_zip.js";
import { buildZip } from "./archive.ts";
import type { ExportData } from "./export.ts";

self.onmessage = async (event: MessageEvent<{ data: ExportData; includeRaw: boolean }>) => {
  try {
    await init();
  } catch {
    self.postMessage({ unavailable: true });
    return;
  }
  try {
    const { data, includeRaw } = event.data;
    const archive = buildZip(data, includeRaw);
    self.postMessage({ archive }, { transfer: [archive.buffer] });
  } catch (error) {
    self.postMessage({ error: error instanceof Error ? error.message : "Could not build the export ZIP." });
  }
};

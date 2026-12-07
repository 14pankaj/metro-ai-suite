// SPDX-FileCopyrightText: (C) 2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0

import { createReadStream, existsSync, lstatSync, realpathSync, statSync } from "node:fs";
import { resolve, sep } from "node:path";
import type { Response } from "express";

// Both the monitor directory and the file are checked against their parent on the
// resolved strings before any filesystem call; `startsWith(dir + sep)` also rejects
// the directory itself.
function resolveContainedFile(segmentsDir: string, monitorId: string, candidate: string): string | undefined {
  const lexicalBase = resolve(segmentsDir);
  const basePrefix = lexicalBase.endsWith(sep) ? lexicalBase : lexicalBase + sep;
  const lexicalRoot = resolve(lexicalBase, monitorId);
  if (!lexicalRoot.startsWith(basePrefix)) return undefined;
  const prefix = lexicalRoot + sep;
  const lexicalCandidate = resolve(lexicalRoot, candidate);
  if (!lexicalCandidate.startsWith(prefix)) return undefined;
  if (!existsSync(lexicalRoot) || !existsSync(lexicalCandidate)) return undefined;
  if (lstatSync(lexicalRoot).isSymbolicLink()) return undefined;
  const realRoot = realpathSync(lexicalRoot);
  const realCandidate = realpathSync(lexicalCandidate);
  const realPrefix = realRoot.endsWith(sep) ? realRoot : realRoot + sep;
  if (!realCandidate.startsWith(realPrefix)) return undefined;
  // A symlink anywhere below root changes the resolved tail, so an unchanged tail
  // means every component under root is a real file or directory.
  if (realCandidate !== realPrefix + lexicalCandidate.slice(prefix.length)) return undefined;
  return realCandidate;
}

export function sendSnapshot(res: Response, segmentsDir: string, monitorId: string): void {
  const file = resolveContainedFile(segmentsDir, monitorId, "latest.jpg");
  if (!file) {
    res.status(404).json({ error: "Snapshot not found" });
    return;
  }
  res.set({ "Cache-Control": "no-store", "Content-Type": "image/jpeg", "X-Content-Type-Options": "nosniff" });
  createReadStream(file).pipe(res);
}

/** Resolve an mp4 under this monitor's segment dir, or undefined if it escapes. */
export function resolveMonitorMp4(segmentsDir: string, monitorId: string, clipPath: string): string | undefined {
  const candidate = resolveContainedFile(segmentsDir, monitorId, clipPath);
  if (!candidate || !candidate.toLowerCase().endsWith(".mp4")) return undefined;
  return candidate;
}

export function sendMp4(res: Response, segmentsDir: string, monitorId: string, clipPath: string, range?: string): void {
  const candidate = resolveMonitorMp4(segmentsDir, monitorId, clipPath);
  if (!candidate) {
    res.status(404).json({ error: "Clip not found" });
    return;
  }
  const size = statSync(candidate).size;
  if (!range) {
    res.set({ "Content-Type": "video/mp4", "Content-Length": String(size), "Accept-Ranges": "bytes" });
    createReadStream(candidate).pipe(res);
    return;
  }
  const match = /^bytes=(\d*)-(\d*)$/.exec(range);
  if (!match) {
    res.status(416).set("Content-Range", `bytes */${size}`).end();
    return;
  }
  const suffixLength = !match[1] && match[2] ? Number(match[2]) : undefined;
  const start = suffixLength !== undefined ? Math.max(size - suffixLength, 0) : Number(match[1]);
  const end = suffixLength !== undefined ? size - 1 : match[2] ? Number(match[2]) : size - 1;
  if (suffixLength === 0 || !Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 0 || end < start || end >= size) {
    res.status(416).set("Content-Range", `bytes */${size}`).end();
    return;
  }
  res.status(206).set({
    "Content-Type": "video/mp4",
    "Content-Length": String(end - start + 1),
    "Content-Range": `bytes ${start}-${end}/${size}`,
    "Accept-Ranges": "bytes",
  });
  createReadStream(candidate, { start, end }).pipe(res);
}
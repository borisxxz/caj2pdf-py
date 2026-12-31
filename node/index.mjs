// SPDX-License-Identifier: MIT
import { constants, copyFile, lstat, mkdtemp, open, rm, rmdir } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import * as runtime from "../wasm/pkg/node.mjs";

export * from "../wasm/pkg/node.mjs";

if (runtime.NATIVE_FONT_PREFLIGHT !== true || runtime.HNB_TEXT_GUARD !== 2) {
  throw new Error("Rebuild wasm/pkg to enable native C8/HN-B font preflight");
}
const { checkAbort, convert, convertReadable } = runtime;

// Stage only inside a private directory. A failed write or a late cancellation
// must never cause cleanup to unlink the caller's destination.
async function writeNewPdf(operation, wasm, source, destination, options) {
  const path = destination instanceof URL ? fileURLToPath(destination) : destination;
  if (typeof path !== "string" || !path) throw new TypeError("An output file path is required");
  const target = resolve(path);
  checkAbort(options.signal);
  // Reject existing paths (including dangling links) before reading the input.
  const existing = await lstat(target).catch((error) => {
    if (error.code !== "ENOENT") throw error;
  });
  if (existing) throw Object.assign(new Error("Output already exists"), { code: "EEXIST" });

  const folder = await mkdtemp(join(dirname(target), ".caj2pdf-"));
  const staged = join(folder, "output.pdf");
  let file;
  try {
    file = await open(staged, "wx", 0o600);
    let report;
    try {
      report = await operation(wasm, source, {
        async writeChunk(bytes, signal) {
          checkAbort(signal);
          // The upstream sink protocol resubmits any unwritten suffix.
          return (await file.write(bytes)).bytesWritten;
        },
        async flush(signal) {
          checkAbort(signal);
          await file.sync();
        },
      }, options);
      const { size } = await file.stat({ bigint: true });
      if (size === 0n || size !== report.outputBytesWritten) {
        throw new Error("Incomplete PDF output");
      }
    } finally {
      await file.close();
    }
    checkAbort(options.signal);
    // The check above is only an early exit. Enforce exclusivity at copy time
    // too, in case another writer claimed the name while the Worker ran.
    await copyFile(staged, target, constants.COPYFILE_EXCL);
    return report;
  } finally {
    if (file) await rm(staged, { force: true });
    await rmdir(folder);
  }
}

export function convertFile(wasm, source, destination, options = {}) {
  return writeNewPdf(convert, wasm, source, destination, options);
}

export function convertReadableFile(wasm, stream, destination, options = {}) {
  return writeNewPdf(convertReadable, wasm, stream, destination, options);
}

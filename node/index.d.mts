// SPDX-License-Identifier: MIT
import type { convert, convertReadable } from "../wasm/pkg/node.mjs";

export * from "../wasm/pkg/node.mjs";

/** Convert a seekable input into a new local file. Never replaces an existing path. */
export declare function convertFile(
  wasm: Parameters<typeof convert>[0],
  source: Parameters<typeof convert>[1],
  destination: string | URL,
  options?: Parameters<typeof convert>[3],
): ReturnType<typeof convert>;

/** Spool a bounded stream and convert it into a new local file. */
export declare function convertReadableFile(
  wasm: Parameters<typeof convertReadable>[0],
  stream: Parameters<typeof convertReadable>[1],
  destination: string | URL,
  options?: Parameters<typeof convertReadable>[3],
): ReturnType<typeof convertReadable>;

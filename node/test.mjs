// SPDX-License-Identifier: MIT
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { writeFileSync } from "node:fs";
import { mkdtemp, open, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Readable, Writable } from "node:stream";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { promisify } from "node:util";
import * as api from "./index.mjs";

// Two synthetic pages and one bookmark. Layout adapted from the MIT-licensed
// js/test/helpers.mjs in rwv/caj2pdf-rust at 5d5b3e4 (see LICENSE).
function syntheticCaj() {
  const objects = Buffer.from(
    "3 0 obj\n<< /Type /Page /Parent 5 0 R /MediaBox [0 0 240 160] /Resources << >> >>\nendobj\n" +
    "4 0 obj\n<< /Type /Page /Parent 5 0 R /MediaBox [0 0 360 240] /Resources << >> >>\nendobj\n" +
    "5 0 obj\n<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>\nendobj\n",
  );
  const table = 0x400;
  const header = Buffer.alloc(table + 24);
  header.write("CAJ\0");
  header.writeUInt32LE(2, 0x10);
  header.writeUInt32LE(table, 0x14);
  header.writeUInt32LE(1, 0x110);
  header.write("Offline", 0x114);
  header.write("1", 0x114 + 280);
  header.writeUInt32LE(1, 0x114 + 304);
  header.writeUInt32LE(header.length, table);
  header.writeUInt32LE(objects.length, table + 4);
  header.writeUInt32LE(3, table + 8);
  header.writeUInt32LE(header.length + objects.length, table + 12);
  header.writeUInt32LE(4, table + 20);
  return Buffer.concat([header, objects]);
}

const wasm = await api.loadModule();
const data = syntheticCaj();
const example = fileURLToPath(new URL("./example.mjs", import.meta.url));
const execute = promisify(execFile);
const run = (...args) => execute(process.execPath, [example, ...args], { windowsHide: true });

async function workspace(t) {
  const folder = await mkdtemp(join(tmpdir(), "caj2pdf-node-"));
  t.after(() => rm(folder, { recursive: true, force: true }));
  const source = join(folder, "合成 & fixture.caj");
  await writeFile(source, data, { flag: "wx" });
  return { folder, source, target: join(folder, "result.pdf") };
}

test("inspect accepts a path, file URL, borrowed fd and Blob", async (t) => {
  const { source } = await workspace(t);
  const handle = await open(source, "r");
  try {
    for (const input of [source, pathToFileURL(source), handle.fd, new Blob([data])]) {
      const info = await api.inspect(wasm, input);
      assert.equal(info.format, "caj");
      assert.equal(info.pageCount, 2);
      assert.equal(info.bookmarkCount, 1);
      assert.ok(info.inputBytesRead > 0n);
    }
    assert.equal((await handle.stat()).size, data.length);
  } finally {
    await handle.close();
  }
});

test("file conversion produces a readable two-page PDF and leaves the source intact", async (t) => {
  const { folder, source, target } = await workspace(t);
  const progress = [];
  const report = await api.convertFile(wasm, source, pathToFileURL(target), {
    chunkSize: 128,
    progress: (value) => progress.push(value),
  });
  assert.equal(report.format, "caj");
  assert.equal(report.pagesConverted, 2);
  assert.equal(report.bookmarksWritten, 1);
  assert.equal(progress.at(-1), 1);
  const pdf = await readFile(target);
  assert.equal(pdf.subarray(0, 5).toString(), "%PDF-");
  assert.equal(report.outputBytesWritten, BigInt(pdf.length));
  assert.equal((await api.inspect(wasm, target)).pageCount, 2);
  assert.deepEqual(await readFile(source), data);
  assert.equal((await readdir(folder)).length, 2);
});

test("Node Writable sink stays caller-owned and receives complete output", async () => {
  const chunks = [];
  const output = new Writable({
    write(bytes, encoding, done) { chunks.push(Buffer.from(bytes)); done(); },
  });
  try {
    const report = await api.convert(wasm, new Blob([data]), api.nodeWritableSink(output), {
      includeBookmarks: false,
    });
    assert.equal(output.writableEnded, false);
    assert.equal(report.bookmarksWritten, 0);
    assert.equal(report.outputBytesWritten, BigInt(Buffer.concat(chunks).length));
  } finally {
    output.end();
  }
});

test("existing input, existing output and mid-conversion collisions never get overwritten", async (t) => {
  const { folder, source, target } = await workspace(t);
  await assert.rejects(api.convertFile(wasm, source, source), { code: "EEXIST" });
  let claimed = false;
  await assert.rejects(api.convertFile(wasm, source, target, {
    progress() {
      if (!claimed) {
        writeFileSync(target, "other writer", { flag: "wx" });
        claimed = true;
      }
    },
  }), { code: "EEXIST" });
  assert.ok(claimed);
  await assert.rejects(api.convertFile(wasm, source, target), { code: "EEXIST" });
  assert.deepEqual(await readFile(source), data);
  assert.equal(await readFile(target, "utf8"), "other writer");
  assert.equal((await readdir(folder)).length, 2);
});

test("readable input uses a bounded spool and cleans up on overflow and success", async (t) => {
  const { folder, target } = await workspace(t);
  const stream = () => Readable.from([data.subarray(0, 80), data.subarray(80)]);
  await assert.rejects(api.convertReadableFile(wasm, stream(), target, {
    maxSpoolBytes: 81n, tempDirectory: folder,
  }));
  assert.equal((await readdir(folder)).length, 1);
  const report = await api.convertReadableFile(wasm, stream(), target, {
    maxSpoolBytes: BigInt(data.length), tempDirectory: folder,
  });
  assert.equal(report.pagesConverted, 2);
  assert.equal((await readdir(folder)).length, 2);
});

test("invalid input, output limits and cancellation leave no file or staging directory", async (t) => {
  const { folder, source, target } = await workspace(t);
  await assert.rejects(api.convertFile(wasm, new Blob(["invalid synthetic input"]), target));
  await assert.rejects(api.convertFile(wasm, source, target, { limits: { maxOutputBytes: 16n } }));
  const controller = new AbortController();
  await assert.rejects(api.convertFile(wasm, source, target, {
    signal: controller.signal, progress: () => controller.abort(),
  }), { name: "AbortError" });
  await assert.rejects(api.convertFile(wasm, source, target, { signal: controller.signal }), { name: "AbortError" });
  assert.deepEqual(await readFile(source), data);
  assert.equal((await readdir(folder)).length, 1);
});

test("the CLI reports JSON, refuses reuse and accepts paths with spaces", async (t) => {
  const { source, target } = await workspace(t);
  const info = JSON.parse((await run("inspect", source)).stdout);
  assert.equal(info.pageCount, 2);
  assert.equal(typeof info.inputBytesRead, "string");
  const report = JSON.parse((await run("convert", source, target, "--no-bookmarks")).stdout);
  assert.equal(report.bookmarksWritten, 0);
  const output = await readFile(target);
  await assert.rejects(run("convert", source, target), { code: 1 });
  await assert.rejects(run("convert", source), { code: 2 });
  assert.deepEqual(await readFile(target), output);
  assert.deepEqual(await readFile(source), data);
});

test("the CLI accepts binary standard input without buffering it as text", async (t) => {
  const { target } = await workspace(t);
  const pending = run("convert", "-", target);
  pending.child.stdin.end(data);
  const report = JSON.parse((await pending).stdout);
  assert.equal(report.pagesConverted, 2);
  assert.equal((await api.inspect(wasm, target)).format, "pdf");
});

test("the CLI never mistakes an option for a missing path", async (t) => {
  const { folder, source } = await workspace(t);
  const invoke = (...args) => execute(process.execPath, [example, ...args], {
    cwd: folder, windowsHide: true,
  });
  for (const args of [
    [source, "--no-bookmarks"], [source, "--no-bookmark"], [source, "-"],
    [source, "out.pdf", "--no-bookmarks", "--no-bookmarks"],
    [source, "out.pdf", "--font-cjk", "only.ttf"],
    [source, "out.pdf", "--font-latin", "file", "--font-cjk", "--no-bookmarks"],
    [source, "out.pdf", "--font-latin", "a", "--font-cjk", "b", "--font-cjk", "c"],
  ]) {
    await assert.rejects(invoke("convert", ...args), { code: 2, stdout: "" });
  }
  assert.equal((await readdir(folder)).length, 1);
  await writeFile(join(folder, "-in.caj"), data, { flag: "wx" });
  assert.equal(JSON.parse((await invoke("inspect", "--", "-in.caj")).stdout).pageCount, 2);
  const report = await invoke("convert", "--no-bookmarks", "--", "-in.caj", "-out.pdf");
  assert.equal(JSON.parse(report.stdout).bookmarksWritten, 0);
  assert.equal((await api.inspect(wasm, join(folder, "-out.pdf"))).pageCount, 2);
});

test("the CLI distinguishes missing documents, fonts, output directories and build files", async (t) => {
  const { folder, source, target } = await workspace(t);
  const invoke = (...args) => execute(process.execPath, [example, "convert", ...args], {
    cwd: folder, windowsHide: true,
  });
  await assert.rejects(invoke("missing.wasm", target), { code: 1, stderr: /输入文件/ });
  await assert.rejects(invoke(source, "missing/out.pdf"), { code: 1, stderr: /目录/ });
  await assert.rejects(invoke(source, target, "--font-cjk", "missing", "--font-latin", "a"),
    { code: 1, stderr: /字体文件/ });
  const standalone = join(folder, "example.mjs");
  await writeFile(standalone, await readFile(example), { flag: "wx" });
  await assert.rejects(execute(process.execPath, [standalone, "convert", source, target], {
    windowsHide: true,
  }), { code: 1, stderr: /wasm\/pkg/ });
  assert.deepEqual(await readFile(source), data);
  assert.equal((await readdir(folder)).length, 2);
});

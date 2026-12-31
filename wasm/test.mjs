// Synthetic input only. See caj2pdf-rust v0.8.1 js/test/helpers.mjs for the CAJ layout.
import assert from "node:assert/strict";
import { lstat, readdir, readFile } from "node:fs/promises";
import test from "node:test";
import * as browser from "./pkg/browser.mjs";
import { convert, HNB_TEXT_GUARD, inspect, loadModule, NATIVE_FONT_PREFLIGHT } from "./pkg/node.mjs";
import { checkHeaders, limit, selection } from "./selection.mjs";

const engine = await loadModule();

test("the offline package has both adapters, their types and only the current Worker", async () => {
  const pkg = new URL("./pkg/", import.meta.url);
  const worker = "internal/worker-preflight-v2.mjs";
  const files = [
    "LICENSE", "caj2pdf_wasm.wasm",
    "browser.mjs", "browser.d.mts", "node.mjs", "node.d.mts", "io.mjs", "io.d.mts",
    "internal/run.mjs", "internal/spool-write.mjs", worker,
  ];
  const entries = await readdir(pkg, { recursive: true });
  const paths = entries.map(path => path.replaceAll("\\", "/"));
  assert.deepEqual(paths.sort(), ["internal", ...files].sort());
  for (const file of files) {
    const info = await lstat(new URL(file, pkg));
    assert.ok(info.isFile() && info.size > 0, `missing or empty package file: ${file}`);
  }
  for (const name of ["browser", "node"]) {
    const adapter = await readFile(new URL(`${name}.mjs`, pkg), "utf8");
    assert.ok(adapter.includes(`./${worker}`), `${name} adapter uses an outdated Worker`);
    const types = await readFile(new URL(`${name}.d.mts`, pkg), "utf8");
    assert.match(types, /NATIVE_FONT_PREFLIGHT: true/);
    assert.match(types, /HNB_TEXT_GUARD: 2/);
  }
  assert.equal(browser.NATIVE_FONT_PREFLIGHT, true);
  assert.equal(browser.HNB_TEXT_GUARD, 2);
});

test("the browser loader compiles the local WASM without an HTTP server", async () => {
  const bytes = await readFile(new URL("./pkg/caj2pdf_wasm.wasm", import.meta.url));
  const url = URL.createObjectURL(new Blob([bytes], { type: "application/wasm" }));
  try {
    const module = await browser.loadModule(url);
    assert.deepEqual(WebAssembly.Module.exports(module), WebAssembly.Module.exports(engine));
  } finally {
    URL.revokeObjectURL(url);
  }
});

test("fonts are opt-in, paired, size-limited and never read by selection", () => {
  const file = { size: 64 };
  const cjk = { name: "synthetic.TTC", size: 40 };
  const latin = { name: "synthetic.otf", size: 24 };
  assert.equal(selection(file).fonts, false);
  assert.equal(selection(file, cjk).role, "latin");
  assert.equal(selection(file, undefined, latin).role, "cjk");
  assert.deepEqual(selection(file, cjk, latin).fonts, { cjk, latin });
  assert.equal(selection(file, { ...cjk, size: 0 }, latin).role, "cjk");
  assert.equal(selection(file, cjk, { ...latin, name: "x.zip" }).role, "latin");
  assert.ok(selection({ size: limit - 63 }, cjk, latin).error);
  assert.ok(selection({ size: limit - 64 }, cjk, latin).fonts);
});

test("header failures identify the affected role and support cancellation", async () => {
  const signal = new AbortController().signal;
  const prefix = new Blob([new Uint8Array([0, 1, 0, 0]), new Uint8Array(8)]);
  const bad = new Blob(["not a font file"]);
  assert.equal((await checkHeaders({ cjk: prefix, latin: bad }, signal)).role, "latin");
  assert.equal((await checkHeaders({ cjk: bad, latin: prefix }, signal)).role, "cjk");
  await assert.rejects(checkHeaders({ cjk: prefix }, AbortSignal.abort()), { name: "AbortError" });
});

function documentBlob() {
  const content = "0.2 0.4 0.6 rg 20 10 40 60 re f\n";
  const objects = [
    "3 0 obj\n<< /Type /Page /Parent 4 0 R /MediaBox [0 0 215 117] /Resources << >> /Contents 5 0 R >>\nendobj\n",
    "4 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n",
    `5 0 obj\n<< /Length ${content.length} >>\nstream\n${content}endstream\nendobj\n`,
  ].join("");
  const table = 0x400;
  const header = Buffer.alloc(table + 12);
  header.write("CAJ\0");
  header.writeUInt32LE(1, 0x10);
  header.writeUInt32LE(table, 0x14);
  header.writeUInt32LE(1, 0x110);
  header.write("Chapter", 0x114);
  header.write("1", 0x114 + 280);
  header.writeUInt32LE(1, 0x114 + 304);
  header.writeUInt32LE(header.length, table);
  header.writeUInt32LE(objects.length, table + 4);
  header.writeUInt32LE(3, table + 8);
  return new Blob([header, objects]);
}

async function render(source, options) {
  const chunks = [];
  let flushed = false;
  const report = await convert(engine, source, {
    async writeChunk(bytes) { chunks.push(bytes); return bytes.length; },
    async flush() { flushed = true; },
  }, options);
  assert.equal(flushed, true);
  const pdf = Buffer.concat(chunks);
  assert.equal(Number(report.outputBytesWritten), pdf.length);
  return { report, pdf };
}

test("the local Rust WebAssembly exports both operations and the native font probe", () => {
  assert.ok(engine instanceof WebAssembly.Module);
  assert.equal(NATIVE_FONT_PREFLIGHT, true);
  assert.equal(HNB_TEXT_GUARD, 2);
  const names = WebAssembly.Module.exports(engine).map(item => item.name);
  for (const symbol of [
    "caj2pdf_inspect", "caj2pdf_convert", "caj2pdf_native_font_mode", "caj2pdf_hnb_text_guard",
  ]) {
    assert.ok(names.includes(symbol), `Missing WASM export ${symbol}. Rebuild the entire wasm/pkg.`);
  }
});

test("the Worker refuses a module without the HN-B text guard", async () => {
  const empty = new WebAssembly.Module(Uint8Array.of(0, 97, 115, 109, 1, 0, 0, 0));
  await assert.rejects(inspect(empty, documentBlob()), /Outdated wasm\/pkg/);
});

test("unknown HN-B text modes on a later page fail before any sink calls", async () => {
  const bytes = Buffer.alloc(272);
  bytes.write("HN");
  bytes.writeUInt32LE(0xc8, 4);
  bytes.writeUInt32LE(0xc8, 136);
  bytes.writeUInt32LE(2, 144);
  bytes.writeUInt32LE(256, 216); // First row has no text.
  bytes.writeUInt32LE(256, 236);
  bytes.writeUInt32LE(16, 240);
  [0x8001, 60, 0x8002, 0x1084, 30, 0xd6d0, 0x8004, 39]
    .forEach((word, i) => bytes.writeUInt16LE(word, 256 + 2 * i));
  const sink = {
    async writeChunk() { assert.fail("unexpected write"); },
    async flush() { assert.fail("unexpected flush"); },
  };
  const font = new Blob(["font data must not be needed to reject this mode"]);
  for (const mode of [1, 3, 0xffffffff]) {
    bytes.writeUInt32LE(mode, 148);
    for (const fonts of [false, { cjk: font, latin: font }]) {
      await assert.rejects(convert(engine, new Blob([bytes]), sink, { format: "hn", hnc8: { fonts } }),
        { code: "HNC8", message: /unsupported HN-B native text mode/ });
    }
  }
});

test("native C8 preflight refuses missing fonts before opening the sink", async () => {
  // syntheticNativeC8 from rwv/caj2pdf-rust v0.8.1 js/test/hnc8-fixtures.mjs (MIT).
  const bytes = Buffer.alloc(116);
  bytes[0] = 0xc8;
  bytes.writeUInt32LE(1, 8);
  bytes.writeUInt32LE(2, 12);
  bytes.writeUInt16LE(100, 32);
  bytes.writeUInt16LE(200, 34);
  bytes.writeUInt32LE(100, 80);
  bytes.writeUInt32LE(16, 84);
  bytes.writeUInt32LE(bytes.length, 96);
  [0x8001, 60, 0x8002, 0x1084, 30, 0xa0c1, 0x8004, 39]
    .forEach((word, i) => bytes.writeUInt16LE(word, 100 + 2 * i));
  const source = new Blob([bytes]);
  assert.equal((await inspect(engine, source)).pageCount, 1);
  let touched = false;
  const sink = {
    async writeChunk(chunk) { touched = true; return chunk.length; },
    async flush() { touched = true; },
  };
  for (const options of [{}, { format: "c8", hnc8: { fonts: false } }]) {
    await assert.rejects(convert(engine, source, sink, options),
      { code: "HNC8", message: /requires explicit local fonts/ });
  }
  const readError = new Error("Synthetic read failure");
  const unreadable = new Blob([bytes]);
  unreadable.slice = () => { throw readError; };
  await assert.rejects(convert(engine, unreadable, sink), error => error === readError);
  assert.equal(touched, false);
});

test("a synthetic CAJ converts to a PDF with the same page, drawing and bookmark", async () => {
  const source = documentBlob();
  const info = await inspect(engine, source);
  assert.equal(info.format, "caj");
  assert.equal(info.pageCount, 1);
  assert.equal(info.bookmarkCount, 1);
  const { report, pdf } = await render(source, { chunkSize: 64 });
  assert.equal(report.format, "caj");
  assert.equal(report.pagesConverted, 1);
  assert.equal(report.bookmarksWritten, 1);
  const text = pdf.toString("latin1");
  assert.match(text, /^%PDF-/);
  assert.match(text, /20 10 40 60 re f/);
  assert.match(text, /\/Outlines\b/);
  const offset = Number(text.match(/startxref\s+(\d+)\s+%%EOF\s*$/)?.[1]);
  assert.equal(text.slice(offset, offset + 4), "xref");
  const generated = new Blob([pdf]);
  assert.equal((await inspect(engine, generated)).pageCount, 1);
  assert.deepEqual((await render(generated)).pdf, pdf);
});

test("the caller can disable bookmarks and automatic fonts", async () => {
  const { report, pdf } = await render(documentBlob(), {
    includeBookmarks: false, hnc8: { fonts: false },
  });
  assert.equal(report.bookmarksWritten, 0);
  assert.doesNotMatch(pdf.toString("latin1"), /\/Outlines\b/);
});

test("invalid input, limits, cancellation and sink errors reject", async () => {
  await assert.rejects(render(new Blob(["unknown"])), { code: "UNSUPPORTED_FORMAT" });
  await assert.rejects(render(documentBlob(), { limits: { maxInputBytes: 32 } }),
    error => error.code?.endsWith("LIMIT_EXCEEDED"));
  await assert.rejects(render(documentBlob(), { signal: AbortSignal.abort() }), { name: "AbortError" });
  const failure = new Error("Synthetic output failure");
  await assert.rejects(convert(engine, documentBlob(), {
    async writeChunk() { throw failure; },
    async flush() {},
  }), error => error === failure);
});

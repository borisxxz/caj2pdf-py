// SPDX-License-Identifier: MIT
const [command, input, output, flag, ...extra] = process.argv.slice(2);
const inspectOnly = command === "inspect" && input && input !== "-" && output === undefined;
const convert = command === "convert" && input && output && output !== "-" && !extra.length &&
  (flag === undefined || flag === "--no-bookmarks");

async function run(signal) {
  const api = await import("./index.mjs");
  const wasm = await api.loadModule();
  if (inspectOnly) {
    const { format, pageCount, bookmarkCount, inputBytesRead } = await api.inspect(wasm, input, { signal });
    return { format, pageCount, bookmarkCount, inputBytesRead };
  }
  const options = { signal, includeBookmarks: flag !== "--no-bookmarks" };
  return input === "-"
    ? api.convertReadableFile(wasm, process.stdin, output, options)
    : api.convertFile(wasm, input, output, options);
}

if (!inspectOnly && !convert) {
  console.error("用法\n  node node/example.mjs inspect INPUT\n  node node/example.mjs convert INPUT|- OUTPUT.pdf [--no-bookmarks]");
  process.exitCode = 2;
} else {
  const controller = new AbortController();
  const abort = () => controller.abort();
  process.once("SIGINT", abort);
  try {
    const report = await run(controller.signal);
    console.log(JSON.stringify(report, (_, value) => typeof value === "bigint" ? String(value) : value));
  } catch (error) {
    if (error.code === "ERR_MODULE_NOT_FOUND" || (error.code === "ENOENT" && error.path?.endsWith(".wasm"))) {
      console.error("缺少本地绑定或 WASM，请先按 wasm/README.md 构建 wasm/pkg。");
    } else if (error.code === "EEXIST") {
      console.error("输出已存在，请指定新的文件名。");
    } else {
      console.error("本地处理失败", error.code ?? error.name);
    }
    process.exitCode = controller.signal.aborted ? 130 : 1;
  } finally {
    process.off("SIGINT", abort);
  }
}

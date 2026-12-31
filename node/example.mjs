// SPDX-License-Identifier: MIT
import { resolve } from "node:path";

function parse([command, ...args]) {
  if (command !== "inspect" && command !== "convert") return;
  const paths = [];
  const fonts = {};
  let literal = false;
  let includeBookmarks = true;
  for (let i = 0; i < args.length; i++) {
    const token = args[i];
    if (!token) return;
    if (literal || !token.startsWith("-") || token === "-") {
      paths.push(token);
    } else if (token === "--") {
      literal = true;
    } else if (command === "inspect") {
      return;
    } else if (token === "--no-bookmarks" && includeBookmarks) {
      includeBookmarks = false;
    } else if (token === "--font-cjk" || token === "--font-latin") {
      const role = token.slice("--font-".length);
      const path = args[++i];
      if (fonts[role] || !path || path.startsWith("-")) return;
      fonts[role] = path;
    } else {
      return;
    }
  }
  const [input, output] = paths;
  if (command === "inspect") {
    if (paths.length === 1 && input !== "-") return { input };
    return;
  }
  if (paths.length !== 2 || output === "-" || Boolean(fonts.cjk) !== Boolean(fonts.latin)) return;
  return { input, output, includeBookmarks, fonts: fonts.cjk ? fonts : false };
}

async function run(api, wasm, { input, output, includeBookmarks, fonts }, signal) {
  if (!output) {
    const { format, pageCount, bookmarkCount, inputBytesRead } = await api.inspect(wasm, input, { signal });
    return { format, pageCount, bookmarkCount, inputBytesRead };
  }
  const options = { signal, includeBookmarks, hnc8: { fonts } };
  return input === "-"
    ? api.convertReadableFile(wasm, process.stdin, output, options)
    : api.convertFile(wasm, input, output, options);
}

function diagnostic(error, args) {
  if (error.message === "Outdated wasm/pkg") {
    return "转换器版本不一致，请重新构建完整的 wasm/pkg。";
  }
  // A relative stat() request can be reported as an absolute path on Windows.
  const matches = file => typeof error.path === "string" && resolve(error.path) === resolve(file);
  switch (error.code) {
    case "MODULE_NOT_FOUND":
    case "ERR_MODULE_NOT_FOUND":
      return "转换器工作线程缺少模块，请检查 wasm/pkg 是否完整。";
    case "EEXIST":
      return "输出已存在，请指定新的文件名。";
    case "ENOENT":
    case "ENOTDIR":
      if (matches(args.input)) return "找不到输入文件，请检查路径。";
      if (args.fonts && [args.fonts.cjk, args.fonts.latin].some(matches)) {
        return "找不到字体文件，请检查 --font-cjk 和 --font-latin 的路径。";
      }
      return "找不到目录，请检查输出和临时目录。";
    case "HNC8":
      if (error.message.endsWith("unsupported HN-B native text mode")) {
        return "暂不支持此 HN-B 文档的文字模式。为避免丢失文字，已停止转换。请用原阅读器查看。";
      }
      if (error.message.endsWith("unverified HN-B mode-0 image composition")) {
        return "暂不支持 HN-B 模式 0 的图文混排页。请保留原件，用原阅读器查看（HNC8）。";
      }
      if (!args.fonts && /requires explicit local fonts/.test(error.message)) {
        return "文档含原生文字。请同时指定 --font-cjk 和 --font-latin，避免转换时丢失文字。";
      }
      if (args.fonts && /font|glyph|TrueType|OpenType/i.test(error.message)) {
        return "文字页转换失败，请核对字体格式和字符覆盖范围（HNC8）。";
      }
      return "HN/C8 文档无法转换，请检查文件完整性和支持的页面类型（HNC8）。";
    case "INVALID_INPUT":
      if (args.fonts && /explicit native font/.test(error.message)) {
        return "仅 C8 和 HN-B 文字页需要字体，请移除两项字体参数后重试。";
      }
      break;
    case "UNSUPPORTED_FORMAT":
      return error.format === "caa"
        ? "CAA 是目标描述文件，请取得它指向的原始文档后再转换。"
        : "无法识别输入文档或暂不支持此格式（UNSUPPORTED_FORMAT）。";
  }
  if (args.fonts && error.message === "font source must not be empty") {
    return "字体文件为空，请检查 --font-cjk 和 --font-latin。";
  }
  return `本地处理失败 ${error.code ?? error.name}`;
}

const args = parse(process.argv.slice(2));
if (!args) {
  console.error([
    "用法",
    "  node node/example.mjs inspect [--] INPUT",
    "  node node/example.mjs convert [--no-bookmarks] [--font-cjk FILE --font-latin FILE] [--] INPUT|- OUTPUT.pdf",
    "以 - 开头的文件名请加 ./ 前缀，或在输入输出路径前加 --。",
  ].join("\n"));
  process.exitCode = 2;
} else {
  const controller = new AbortController();
  const abort = () => controller.abort();
  process.once("SIGINT", abort);
  let wasm;
  try {
    const api = await import("./index.mjs");
    wasm = await api.loadModule();
    const report = await run(api, wasm, args, controller.signal);
    console.log(JSON.stringify(report, (_, value) => typeof value === "bigint" ? String(value) : value));
  } catch (error) {
    if (controller.signal.aborted) {
      console.error("操作已取消。");
    } else if (!wasm) {
      console.error("无法载入本地绑定或 WASM，请按 wasm/README.md 重新构建完整的 wasm/pkg。");
    } else {
      console.error(diagnostic(error, args));
    }
    process.exitCode = controller.signal.aborted ? 130 : 1;
  } finally {
    process.off("SIGINT", abort);
  }
}

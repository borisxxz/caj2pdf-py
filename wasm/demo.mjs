import { checkHeaders, limit, selection } from "./selection.mjs";

const $ = selector => document.querySelector(selector);
const source = $("#source");
const bookmarks = $("#bookmarks");
const download = $("#download");
const status = $("output");
const progress = $("progress");
const cjk = $("#cjk");
const latin = $("#latin");
const fontError = $("#font-error");
let controller;
let api;
let engine;

function discard() {
  if (download.hasAttribute("href")) URL.revokeObjectURL(download.href);
  download.removeAttribute("href");
  download.hidden = true;
}

function controls() {
  const busy = Boolean(controller);
  const file = source.files[0];
  source.disabled = bookmarks.disabled = busy;
  $("#cancel").hidden = progress.hidden = !busy;
  $(".actions").setAttribute("aria-busy", String(busy));
  const unavailable = busy || !engine || !file?.size || file.size > limit;
  $("fieldset").disabled = $("#inspect").disabled = unavailable;
  $("#convert").disabled = unavailable || Boolean(fontError.textContent);
  $("#clear").disabled = !cjk.files.length && !latin.files.length;
}

function reportFonts({ error, role, fonts }) {
  fontError.textContent = error || "";
  $("#font-state").textContent = error ? "请检查" : fonts ? "已选择" : "可选";
  for (const input of [cjk, latin]) {
    input.setAttribute("aria-invalid", String(Boolean(error && (!role || role === input.id))));
  }
}

function resetFonts() {
  const hadFonts = cjk.files.length || latin.files.length;
  cjk.value = latin.value = "";
  reportFonts({ fonts: false });
  return hadFonts;
}

function selected() {
  discard();
  const cleared = resetFonts();
  const file = source.files[0];
  if (engine) {
    if (!file) status.textContent = "请选择文档。";
    else if (!file.size) status.textContent = "文件为空，请重新选择。";
    else if (file.size > limit) status.textContent = "文件超过 128 MiB，请用命令行处理。";
    else status.textContent = "已选择文档，可以查看信息或转换。";
    if (cleared) status.textContent += "已清空上一份文档的字体。";
  }
  controls();
}

async function run(inspectOnly) {
  const file = source.files[0];
  if (controller || !engine || !file?.size || file.size > limit) return;
  const { fonts, error } = selection(file, cjk.files[0], latin.files[0]);
  if (!inspectOnly && (error || fontError.textContent)) return;
  discard();
  controller = new AbortController();
  controls();
  progress.value = 0;
  status.textContent = inspectOnly ? "正在读取文档信息…" : "正在转换…";
  const options = {
    signal: controller.signal,
    progress: value => { progress.value = value; },
    limits: { maxInputBytes: limit, maxOutputBytes: limit },
  };
  try {
    if (inspectOnly) {
      const info = await api.inspect(engine, file, options);
      options.signal.throwIfAborted();
      status.textContent = `${info.format.toUpperCase()} · 页数 ${info.pageCount ?? "未知"} · 书签 ${info.bookmarkCount ?? "未知"}`;
      return;
    }
    if (fonts) {
      const failure = await checkHeaders(fonts, options.signal);
      options.signal.throwIfAborted();
      if (failure) {
        $("#fonts").open = true;
        reportFonts(failure);
        fontError.focus();
        status.textContent = "请更换无效字体或清空字体后重试。";
        return;
      }
    }
    const chunks = [];
    const sink = {
      async writeChunk(bytes) { chunks.push(bytes); return bytes.length; },
      async flush() {},
    };
    const result = await api.convert(engine, file, sink, {
      ...options, includeBookmarks: bookmarks.checked, hnc8: { fonts },
    });
    options.signal.throwIfAborted();
    const pdf = new Blob(chunks, { type: "application/pdf" });
    download.download = file.name.replace(/\.[^.]+$/, "") + "-converted.pdf";
    download.href = URL.createObjectURL(pdf);
    download.hidden = false;
    const warning = result.outlineOmitted || result.outlineWarnings ? "。请核对目录书签" : "";
    status.textContent = `转换完成，共 ${result.pagesConverted} 页${warning}。`;
  } catch (error) {
    if (options.signal.aborted) {
      status.textContent = "操作已取消。";
    } else if (error.message === "Outdated wasm/pkg") {
      status.textContent = "转换器版本不一致。请重新构建完整的 wasm/pkg，并刷新页面。";
    } else if (error.code === "HNC8" && error.message.endsWith("unsupported HN-B native text mode")) {
      status.textContent = "暂不支持此 HN-B 文档的文字模式。为避免丢失文字，已停止转换。请用原阅读器查看。";
    } else if (error.code === "HNC8" &&
               error.message.endsWith("unverified HN-B mode-0 image composition")) {
      status.textContent = "暂不支持 HN-B 模式 0 的图文混排页。请保留原件，用原阅读器查看。";
    } else {
      status.textContent = `处理失败 · ${error.message}`;
      if (!inspectOnly && /font|glyph|TrueType|OpenType/i.test(error.message)) {
        $("#fonts").open = true;
        if (!fonts && error.code === "HNC8") {
          status.textContent = "文档含原生文字。请选择两项本地字体后重试，避免转换时丢失文字。";
        } else if (fonts && error.code === "INVALID_INPUT") {
          status.textContent += " 普通文档请先清空字体再转换。";
        } else {
          status.textContent += " 请核对字体格式和字符覆盖范围。";
        }
      } else if (error.message === "caj2pdf Worker failed") {
        status.textContent = "转换器工作线程加载失败。请检查 wasm/pkg 是否完整，并刷新页面。";
      }
    }
  } finally {
    controller = undefined;
    controls();
  }
}

source.onchange = selected;
source.oncancel = () => { status.textContent = "文档选择未更改。"; };
for (const input of [cjk, latin]) {
  input.onchange = () => {
    discard();
    const result = selection(source.files[0], cjk.files[0], latin.files[0]);
    reportFonts(result);
    status.textContent = result.error ? "请检查本地字体。" :
      result.fonts ? "已选择两项字体，转换时将读取。" : "已清空字体。";
    controls();
  };
  input.oncancel = () => { status.textContent = "字体选择未更改。"; };
}
$("#clear").onclick = () => {
  discard();
  resetFonts();
  status.textContent = "已清空字体。";
  controls();
  cjk.focus();
};
bookmarks.onchange = () => {
  discard();
  status.textContent = "书签设置已更改，请重新转换。";
};
$("#inspect").onclick = () => run(true);
$("#convert").onclick = () => run(false);
$("#cancel").onclick = () => controller?.abort();
window.addEventListener("pagehide", () => { controller?.abort(); resetFonts(); discard(); });
window.addEventListener("pageshow", event => { if (event.persisted) selected(); });
try {
  api = await import("./pkg/browser.mjs");
  if (api.NATIVE_FONT_PREFLIGHT !== true || api.HNB_TEXT_GUARD !== 2) {
    throw new Error("Outdated wasm/pkg");
  }
  engine = await api.loadModule();
  selected();
} catch {
  source.disabled = bookmarks.disabled = true;
  status.textContent = "无法载入转换器。请按 README 重新构建完整的 wasm/pkg，再通过本地静态服务器打开此页。";
}

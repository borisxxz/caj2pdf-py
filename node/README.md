# 从 Node.js 离线转换 CAJ

需要 Node.js 22 或更高版本。先按 [WASM 构建说明](../wasm/README.md) 在仓库内生成 `wasm/pkg/`。构建时需要 Rust 工具链与锁定的源码和依赖，使用已准备好的源码归档与依赖缓存可以离线构建。运行下面的命令时只需要 Node.js、`node/` 与相邻的 `wasm/pkg/`，保留这两个目录的相对位置。

## 命令行示例

在仓库根目录执行。输入文件保留原样，输出请使用新的文件名，父目录需要提前创建。

```sh
node node/example.mjs inspect "资料.caj"
node node/example.mjs convert "资料.caj" "资料.pdf"
node node/example.mjs convert "图像.c8" "图像.pdf" --no-bookmarks
node node/example.mjs convert "图文.hn" "图文.pdf" --font-cjk "中日韩字体.ttf" --font-latin "拉丁字体.ttf"
node node/example.mjs convert --no-bookmarks -- "-输入.caj" "-结果.pdf"
```

`inspect` 返回格式、页数、书签数和读取字节数。转换成功后返回报告。JSON 中的字节数等 `bigint` 字段以十进制字符串表示。参数错误退出码为 2，处理失败为 1，按 Ctrl+C 中止为 130。已生成的文件不会随中止操作撤销。

转换命令接受 `-` 作为输入，从标准输入读取二进制文档。输入流先暂存到本地临时目录，默认上限为 8 GiB，程序接口可用 `maxSpoolBytes` 调低上限。请为暂存和最终输出留出足够磁盘空间。

选项可以放在转换路径前或后。单独的 `--` 使后续参数按路径处理。名称以连字符开头时，也可使用 `./-文件名`，字体路径请用这种写法。单独的 `-` 仍保留给转换的标准输入。漏写输出名、使用未知或重复选项、只指定一项字体均会在读取文档前报用法错误。

## 避免漏掉原生文字

HN-B 图文混排页在旧构建中可能只输出图片，即使页数正确也会缺少正文。请在干净目录按 [WASM 构建说明](../wasm/README.md) 重新生成整份 `wasm/pkg/`，使用同一版 `node/`。旧包、缺少工作线程或 WASM 文件损坏时，先检查构建目录。之前生成的文件需与原件核对，缺失的文字只能从原件重新转换。

遇到原生文字页，命令行会提示同时提供 `--font-cjk FILE` 和 `--font-latin FILE`。仅使用有权嵌入的本地字体，可以为两项指定同一文件。TTC 默认使用第一个字体，选择其他集合索引请通过编程接口传入 `{ source: path, face: 1 }` 等选项。普通 CAJ、PDF 和图像页无需传字体。程序不会搜索系统字体或下载字体。

如果提示不支持 HN-B 文字模式或模式 0 的图文混排页，请保留原件，用原阅读器查看。此时更换字体无法恢复正文。新版会拒绝混用旧适配器、旧 Worker 或旧 WASM，更新时请保留完整的 `wasm/pkg/` 目录结构。

## 在程序中调用

以下示例可保存为仓库根目录下的 `local.mjs` 并用 `node local.mjs` 执行。多次操作可以共用一个已编译的模块。

```js
import { loadModule, inspect, convertFile } from "./node/index.mjs";

const wasm = await loadModule();
const input = "资料.caj";
const info = await inspect(wasm, input);
const report = await convertFile(wasm, input, "资料.pdf", {
  limits: { maxInputBytes: 128n * 1024n * 1024n },
  signal: AbortSignal.timeout(60_000),
});
console.log(info.pageCount, report.pagesConverted, report.bookmarksWritten);
```

`convertFile(wasm, source, output, options)` 接受本地路径、`file:` URL、打开的文件描述符或 Blob。文件描述符仍由调用者关闭。`convertReadableFile(wasm, stream, output, options)` 接受可读流或异步字节迭代器，可通过 `tempDirectory` 指定已有的暂存目录。两者都先把转换结果写入输出目录下的独立临时目录，检查报告字节数后再用 `COPYFILE_EXCL` 创建目标。同名输入、已有目标和转换期间被其他进程占用的名称都会拒绝覆盖。最终复制并非原子操作，复制开始后无法用取消信号撤销，意外断电或进程被强行终止后请检查输出和临时目录。

## 与上游的关系

运行时使用 [rwv/caj2pdf-rust 的 Node 入口](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/js/node.mjs) 和本地 WebAssembly Worker。模块重导出 `loadModule`、`inspect`、`convert`、`convertReadable`、`convertSpooled`、`spoolToTempFile`、`nodeWritableSink` 及共享 I/O 接口。类型声明见 [index.d.mts](./index.d.mts) 及生成目录中的 `node.d.mts`、`io.d.mts`。直接使用原始 `convert(wasm, source, sink, options)` 时，输出目标及关闭、清理责任属于调用者。

本地版本省去预置字体包和自动加载路径。原生文字页需要显式传入有使用权的本地字体，选项见 `hnc8.fonts`。转换过程不启动 Python 或外部命令，不自动安装依赖，也不上传文档。若同时使用 Python 接口，请按各入口的运行条件分别安装。此目录是仓库内私有模块，未发布到 npm。版权及许可见 [MIT 许可证](./LICENSE)。

## 合成回归

```sh
node --test node/test.mjs
```

测试使用内存生成的双页 CAJ 和本地临时目录，覆盖文件、描述符、Blob、流、书签、字节上限、取消、同名冲突及命令行。

已装好 Python 开发依赖时，在仓库根目录执行 `python wasm/verify.py`，按 [CI 的方式](../wasm/README.md#按-ci-的方式验证)检查完整生成包并运行三组测试。跨语言测试会核对 HN-B、C8 混排页图文提取、缺字体和不支持模式拦截，以及 CAJ、HN-A 的三级书签和跳转页。跳过测试也会返回非零退出码。测试无需样本库、用户文档或网络。

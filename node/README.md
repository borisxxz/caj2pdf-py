# 从 Node.js 离线转换 CAJ

需要 Node.js 22 或更高版本。先按 [WASM 构建说明](../wasm/README.md) 在仓库内生成 `wasm/pkg/`。构建时需要 Rust 工具链与锁定的源码和依赖，使用已准备好的源码归档与依赖缓存可以离线构建。运行下面的命令时只需要 Node.js、`node/` 与相邻的 `wasm/pkg/`，保留这两个目录的相对位置。

## 命令行示例

在仓库根目录执行。输入文件保留原样，输出请使用新的文件名，父目录需要提前创建。

```sh
node node/example.mjs inspect "资料.caj"
node node/example.mjs convert "资料.caj" "资料.pdf"
node node/example.mjs convert "图像.c8" "图像.pdf" --no-bookmarks
```

`inspect` 返回格式、页数、书签数和读取字节数。转换成功后返回报告。JSON 中的字节数等 `bigint` 字段以十进制字符串表示。参数错误退出码为 2，处理失败为 1，按 Ctrl+C 中止为 130。已生成的文件不会随中止操作撤销。

转换命令接受 `-` 作为输入，从标准输入读取二进制文档。输入流先暂存到本地临时目录，默认上限为 8 GiB，程序接口可用 `maxSpoolBytes` 调低上限。请为暂存和最终输出留出足够磁盘空间。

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

测试使用内存生成的双页 CAJ 和本地临时目录，覆盖文件、描述符、Blob、流、书签、字节上限、取消、同名冲突及命令行。无需样本库、用户文档或网络。

# 在浏览器本地转换 CAJ

此目录构建一个本地静态工具。转换在浏览器的 Web Worker 里执行，文件内容不发往服务器。浏览器和 Node 共用同一个 Rust WebAssembly 模块。现有 Python 命令行、桌面版和网页服务保持独立。

## 从干净的源码目录构建

在仓库根目录运行。需要 Python 3.11 或更新版本、Cargo、Rust 1.88 或更新版本及同版本的 `wasm32-unknown-unknown` 标准库。Node 22 或更新版本用于离线测试。若工具链由 rustup 管理，可用 `rustup target list --installed` 核实目标已就绪。构建脚本不安装工具链或目标库。

```sh
python wasm/build.py
node --test wasm/test.mjs
python -m http.server 8000 --bind 127.0.0.1 --directory wasm
```

访问 [本地页面](http://127.0.0.1:8000/)，选择文件后点击「查看信息」或「转换为 PDF」。转换成功后点击「下载 PDF」。更换输入、再次操作或离开页面会撤销上一次下载链接。用 Ctrl+C 停止静态服务。浏览器需要支持模块 Worker 和 WebAssembly。请勿双击 HTML 打开，也不要把待转换的文件放进静态目录。

## HN-B 和 C8 文字页

**旧构建用户请重新生成整份 `wasm/pkg/`。** 旧版转换部分 HN-B 图文页时，可能保留图片却漏掉文字。即使已有 `worker-preflight.mjs`，也需要更新。请在干净检出中构建，整套更新静态目录并刷新页面。先前生成的 PDF 需要自行核对正文，缺失时请保留原件并重新转换。

普通 PDF、CAJ 和图像页可直接转换。遇到需要字体的文字页时，先选文档，再展开「HN-B / C8 文字页字体」，分别选择有权嵌入 PDF 的中日韩字体和拉丁字体。两项可以选同一文件。支持 TTF、OTF 和 TTC 的第一个字体。两个选择框分别计入大小上限。缺少字形、特殊符号映射或字体格式不受支持时仍可能失败。

页面只在点击转换后读取所选字体，不扫描本机、不缓存、不上传。只选一项时仍可查看文档信息，需补选另一项或点击「清空字体」才能转换。换文档会清空字体并撤销旧下载链接。取消文件选择保留原来的设置。使用 Tab 在控件间移动，按 Enter 或空格展开字体设置。

浏览器和 Node.js 共用[上游的文字页检测逻辑](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/crates/caj2pdf-core/src/hnc8/compose/route.rs#L32-L67)及[本仓构建脚本](build.py)添加的检查。检测到需要原生文字的页面而没有字体时，转换在写入前返回 `HNC8`。即使显式传入 `hnc8: { fonts: false }` 也会执行检查。遇到文件读取失败或检测无法完成时请核对原件及构建目录。底层接口调用者仍需在任意转换错误后丢弃未完成的输出。

HN-B 模式 2 支持已验证的图文混排。模式 0 支持部分纯文字页，遇到原生图文混排时会停止转换。其他模式只要有一页声明了文字记录，也会停止转换，避免遗漏正文。纯图片文档仍按图片格式检查。遇到不支持的文字模式时，更换字体无法解决，请用原阅读器查看。

## 离线构建

首次构建从 GitHub 下载固定源码，核实 SHA-256 后以 `cargo build --locked` 编译 `caj2pdf-wasm`。缺少的依赖按上游 `Cargo.lock` 从 crates.io 获取。系统已有 Python 即可运行脚本，无需安装 Python 项目依赖、npm 包或 wasm-pack。生成的 `wasm/pkg/` 已忽略，输出目录已存在时会拒绝覆盖。若使用新的 `--output` 目录单独构建，示例页、测试及 `node/index.mjs` 仍然读取原本的 `wasm/pkg/`。要试用新构建，请在另一份干净检出中生成默认目录，或按相同目录结构单独部署。

完成一次构建并缓存 Cargo 依赖后，可以断网运行，也可在配有相同工具链及缓存的干净工作目录离线构建。请提前保存下列源码归档到静态目录以外。

- [caj2pdf-rust v0.8.1 源码归档](https://codeload.github.com/rwv/caj2pdf-rust/tar.gz/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5)
- 提交 `5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5`
- 归档 SHA-256 为 `5eac860f4ae4ecf481545bf3d60a12e61b428c089684102975fcb2ba65b825ca`。若不匹配，脚本会在解包和编译前停止。

```sh
python wasm/build.py --offline --archive ../caj2pdf-rust.tar.gz
node --test wasm/test.mjs
node --test node/test.mjs
```

构建脚本只修改通过校验后解包的临时副本。它对上游 Rust 的 HN-B 文字检测和 WASM 接口加了保护，生成的两个 JS 入口均使用 `internal/worker-preflight-v2.mjs`。旧 WASM 无法通过该 Worker 的版本检查。

可用 `CARGO_HOME` 选择已缓存依赖的目录。相对路径从启动脚本的工作目录解析。构建时将 Rust 错误位置中的缓存目录映射为 `/cargo`，避免在模块中留下本机用户名。脚本仅为 Cargo 子进程设置 `CARGO_ENCODED_RUSTFLAGS`，保留已有同名变量或 `RUSTFLAGS` 中的参数。需要额外的编译参数时请用这两个环境变量之一传入，Cargo 配置文件的 `rustflags` 优先级较低。比较两次产物时请保持工具链、目标和参数一致。

## 按 CI 的方式验证

在仓库根目录生成 `wasm/pkg/` 后，使用 Node.js 22 或更新版本及装好 Python 开发依赖的环境运行以下命令。

```sh
python wasm/verify.py
```

[验证脚本](verify.py)依次运行 `wasm/test.mjs`、`node/test.mjs` 和 `tests/unit/test_node_native.py`，保留各组的测试输出，并检查临时 JUnit 报告。缺少依赖、空测试文件、跳过、待办或失败都会让命令以非零状态退出。第一组还会核对整套生成包，包括浏览器和 Node 入口、类型声明、Worker 和许可证。

[GitHub CI](../.github/workflows/ci.yml) 中的 `wasm-node` 任务分别使用 Ubuntu 和 Node 22、Windows 和 Node 24。两边都从源码构建。工作流中 `uv` 的 `--offline` 只约束 Python 依赖解析，首次构建仍会下载固定源码和 Cargo 依赖。完全断网时请先按上节的 `--offline --archive` 命令构建。浏览器的选文件、取消和下载仍需通过本地页面验证。

## 复用浏览器接口

在与 `pkg/` 同级的浏览器模块中使用下列接口。调用方提供 `File` 或 `Blob` 输入和可写流，负责关闭流并在失败时丢弃未完成的输出。每次检查或转换会创建独立 Worker，可以传入 `AbortSignal` 取消。

```js
import { convert, inspect, loadModule, webWritableSink } from "./pkg/browser.mjs";

const module = await loadModule();
export async function save(file, writable, signal) {
  const info = await inspect(module, file, { signal });
  const writer = writable.getWriter();
  try {
    const result = await convert(module, file, webWritableSink(writer), { signal });
    await writer.close();
    return { info, result };
  } catch (error) {
    await writer.abort(error).catch(() => {});
    throw error;
  } finally {
    writer.releaseLock();
  }
}
```

- 示例页把输出收集为内存中的 Blob，输入文档和两项所选字体合计限 128 MiB，输出限 128 MiB。处理大文件可改用上述流接口。需要流量控制的页面可在静态服务上设置 `Cross-Origin-Opener-Policy: same-origin` 和 `Cross-Origin-Embedder-Policy: require-corp`。
- 使用 [上游 JS API](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/js/README.md) 的格式识别、转换、页数与书签报告。HN/C8 为实验性支持。能查看页数不保证能转换所有内容。此构建移除自动字体资源加载，不包含字体，也不会下载字体包。开发者可通过 `hnc8: { fonts: { cjk, latin } }` 显式传入两个本地 File。需要指定 TTC 中的其他字体时，角色可用 `{ source: file, face: 1 }` 指定第二个字体。
- `test.mjs` 在内存中生成含矢量图形和书签的单页 CAJ，检查真实 WASM 导出、页数、图形、书签开关、PDF 交叉引用与再次读取，并覆盖错误输入、资源上限、取消和写入失败。测试不需要外部文档。

## 来源和许可

转换核心和适配器来自 [rwv/caj2pdf-rust](https://github.com/rwv/caj2pdf-rust/tree/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5)，Copyright (c) 2026 rwv and contributors，MIT 许可。构建脚本保留上游完整许可到 `pkg/LICENSE`，另见本仓库 [LICENSE](../LICENSE)。独立分发时应保留许可及版权声明，并核对随模块分发的第三方依赖条款。

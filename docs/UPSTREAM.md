# 上游功能对照与本地验证

本仓以 [rwv/caj2pdf-rust 的提交 `5d5b3e4`](https://github.com/rwv/caj2pdf-rust/tree/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5) 为对照。代码遵循[上游 MIT 许可](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/LICENSE)，版权声明和条款见[本仓 LICENSE](../LICENSE)。v0.2.0 的 Windows 成品提供 Python 命令行、桌面和网页批处理。独立的浏览器 WebAssembly 和 Node.js 示例随源码提供，需要另行构建。

## 选择入口

| 用途 | 本地入口 | 运行条件与边界 |
|---|---|---|
| 转换、检查文件、补书签 | [Python CLI](../src/caj2pdf_py/cli.py) | 使用 Python 实现。可从标准输入读取，将完整 PDF 输出到文件或标准输出。保留显式 `convert`、桌面 `gui` 和批处理 `web` |
| 在浏览器本地处理文件 | [WebAssembly 页面](../wasm/README.md) | 从固定的 Rust 源码构建，浏览器在 Worker 内完成转换。只需提供静态页面和模块，文档由用户在浏览器中选择 |
| 在 Node.js 中使用文件或流 | [Node.js 接口](../node/README.md) | 复用同一份 `wasm/pkg/`。保留上游异步 API，并提供只写新文件的 `convertFile` 与 `convertReadableFile` |

Python 本身不依赖 Node 或 Rust。后两种入口的第一次构建可能需要下载公开源码和 Cargo 依赖。有固定归档和依赖缓存时可按构建说明离线完成。运行转换不需要上传文档。不要将待转换文件放入静态服务目录。

## 命令行行为

- [参数和子命令](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/crates/caj2pdf-cli/src/command.rs)支持直接输入路径，以及 `inspect`、`add-bookmarks`。转换可合写 `-qo` 等短选项，`--` 之后的字符串按文件名处理。显式 `convert` 仍需要指定输出。
- [进度](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/crates/caj2pdf-cli/src/progress.rs)以读取到的最远输入位置计算，仅在标准错误流连接终端时显示。显示 100% 还要等待写入结束。`-q` 隐藏进度和系统字体选择信息，保留错误及页面替代警告。使用 `-o -` 时将标准错误与标准输出分开。
- 系统字体配对按[候选顺序和 PostScript 名称](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/crates/caj2pdf-cli/src/system_fonts.rs)核实文件和集合索引。搜索最多检查 20,000 个目录条目，向下最多 6 层，每个文件最多检查 64 个字体。找不到配对时可用 `--fonts` 指定外部字体目录。
- [格式拒绝提示](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/crates/caj2pdf-cli/src/document.rs)区分损坏或未识别输入、暂不支持的格式和 CAA 目标描述文件。遇到 CAA 请获取它指向的原始文档后再转换。检查或转换都不会自动下载原始文档。
- 默认禁止覆盖。需要替换普通旧结果时才使用 `--force`，不得将输入、响应文件或已打开的字体作为输出。`add-bookmarks` 需要来源 CAJ、目标 PDF 和单独的输出路径，至多允许一个输入来自标准输入。请自行确认 CAJ 与 PDF 的页序一致。

## 字体与兼容范围

三个入口均不附送或自动下载字体。Python 兼容参数 `--no-bundled-fonts`，禁用本机自动配对请用 `--no-system-fonts`。浏览器和 Node.js 的底层接口按[上游 JS 适配器](https://github.com/rwv/caj2pdf-rust/tree/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/js)构建，去除了自动字体包加载逻辑。

旧版离线构建移除[自动字体加载](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/js/internal/worker.mjs#L165-L179)时也移除了原生文字检测，部分 HN-B 图文页会仅保留图片。当前构建保留[上游 WASM 的文字检测接口](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/crates/caj2pdf-wasm/src/bridge.rs#L503-L531)。检测到原生文字且未给字体时拒绝写入，Node.js 命令行可传入 `--font-cjk FILE --font-latin FILE`。直接调用 Python 的 `convert()` 时需通过 `ConvertOptions.fonts` 提供字体。Python 命令行仍可自动配对。

上游[原生文字检测](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/crates/caj2pdf-core/src/hnc8/compose/route.rs#L32-L67)会跳过模式 0、2 以外的 HN-B 文档。本仓的 Python 实现和 WASM 构建还会检查这些文档的页面索引。纯图片页可继续转换，任一页声明了文字记录就停止，避免静默丢字。模式 0 可处理部分纯文字页，暂不支持原生图文混排。

[构建脚本](../wasm/build.py)只对校验后解包的临时副本调整上述 Rust 检测逻辑和 `bridge.rs` 接口。生成的两个 JS 入口都使用 `internal/worker-preflight-v2.mjs`，Worker 会检查 WASM 是否包含相应保护。请整套更新生成包，旧结果缺字时请保留原件并重新转换。

处理 HN-B 或 C8 原生文字页时，先在浏览器选择文档，再展开“HN-B / C8 文字页字体”，选择有权嵌入 PDF 的中日韩和拉丁字体。切换文档会清空字体选择。演示页的 TTC 文件使用第一个字体。需要指定其他集合索引时，可在编程接口的 `hnc8.fonts` 中传入[带有 `face` 的字体对象](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/js/io.d.mts#L166-L192)。不同字体的字符覆盖和排版可能不同，详见 [WebAssembly 说明](../wasm/README.md)。

短 TEB 输入在不同入口的检查结果有区别。以 `truncated_teb.teb` 为例，Python 的 `inspect --json` 按[上游 CLI 测试](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/crates/caj2pdf-cli/tests/cli.rs#L700-L710)报告 `TEB` 和 `unsupported_reason: not-implemented`。Node.js 和浏览器沿用[上游 WebAssembly 引擎](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/crates/caj2pdf-wasm/src/engine.rs#L553-L559)的规则，非 CAA 输入缺少页数时返回 `UNSUPPORTED_FORMAT`。两边均拒绝将该样例转换成 PDF。

## 本地复验

在已经装好开发依赖的仓库根目录，用以下测试生成合成输入，检查子命令、文件保护、输出和字体选择。

```sh
python -m pytest -q tests/unit/test_cli.py tests/unit/test_system_fonts.py
```

[GitHub CI](../.github/workflows/ci.yml) 在拉取请求和向 `main`、`master` 推送时运行。Python 任务检查字体和样本，并运行 Ruff、mypy 与默认测试。普通 CI 和 Windows 打包任务均用 `pytest -q -rfEs` 运行默认测试。日志末尾保留失败和报错摘要，若有跳过项，`SKIPPED` 行还会列出跳过位置、数量和原因。

独立的 `wasm-node` 任务在 Ubuntu 搭配 Node.js 22、Windows 搭配 Node.js 24，从固定源码构建 `wasm/pkg/`，再检查生成包并运行三组测试。构建需要访问上游归档及 Cargo 依赖源，测试使用本地合成数据。

本地复核时，先按 [WASM 构建说明](../wasm/README.md)生成完整目录。装好 Python 开发依赖和 Node.js 22 或更高版本后，从仓库根目录运行 `python wasm/verify.py`。该入口与 CI 相同，会检查测试报告。缺少依赖、没有实际测试、跳过或失败都会返回非零退出码。排查单组问题时可以分别运行下面的命令。

```sh
node --test wasm/test.mjs
node --test node/test.mjs
python -m pytest -q -rs tests/unit/test_node_native.py
```

最后一项参考上游 [HN-B 图文混排样例](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/js/test/hnc8-fixtures.mjs#L243-L264)，使用合成 JPEG 和[几何字体生成器](../tests/unit/_font_fixture.py)检查 HN-B、C8 的图文输出。用 pypdf 和 PDFium 核对可提取的「A中」，再检查 JPEG 原始字节和五页 CAJ、HN-A 的三级书签及目标页。直接运行 pytest 时，缺少 Node.js 或 WASM 产物仍会跳过该组，便于只开发 Python 入口。

Python 的输出选项沿用[上游允许以连字符开头的显式路径](https://github.com/rwv/caj2pdf-rust/blob/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5/crates/caj2pdf-cli/src/command.rs)，Node 示例的位置参数可用 `--` 或 `./` 前缀消除歧义。

CI 会在 Node 中通过本地 Blob URL 调用浏览器适配器编译 WASM，并与 Node 入口核对导出接口。浏览器交互仍需单独验证。请通过仅绑定到本机的静态服务访问 `wasm/index.html`，检查选择合成 CAJ、查看页数和书签、转换、下载及取消操作。用独立 PDF 阅读器确认下载结果。

对比 PDF 时先核对页数、尺寸、目录、文字与图像，再按具体格式核对字节。正常 PDF 直通测试要求保留原始字节，修复或重新生成的 PDF 允许内部对象布局有差异。上述测试无法覆盖任意私人文档、系统字体组合及所有操作系统。

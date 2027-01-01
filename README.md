# caj2pdf-py

用 Python 把知网下载的 CAJ、HN、KDH、C8 等文档转换成 PDF，支持批处理和图形界面。

使用方法见[用户指南](docs/USER_GUIDE.md)，便携版可直接打开程序目录下的 `USER_GUIDE.md`。维护者请从仓库的[项目交接](项目交接.md)开始，早期阶段 0–8 的实施记录见[开发进度](PROGRESS.md)。

## v0.2.0 · 文字页保护、系统字体与补书签

**请抽查以前转换的 HN-B 文档，尤其是图文混排页和后续页。** 旧版在部分情况下可能只保留图片。请保留原件，核对正文、页数和图片，发现缺字时用受支持的模式重新转换。升级不会自动修复旧 PDF。

- 任一页声明了当前不支持的 HN-B 文字模式时，程序会停止转换。模式 0 仅支持部分纯文字页，暂不支持原生图文混排。
- 文字页未指定字体且找不到预设时，命令行和批处理会尝试配对已安装的中英文字体。转换前可在「设置」检查已有字体路径。
- 新增 `add-bookmarks`，可将 CAJ 的目录补到页序一致的 PDF 副本。保存到新文件前请核对页序。
- 批处理生成编号文件时，若目标被其他任务占用，会重新选择可用编号。窄窗口可在队列下方查看详情，也可用键盘选择任务。

升级前请退出所有实例，备份原件、结果和便携版 `data` 文件夹。便携版请解压到新的可写目录。

### 从 v0.1.4 升级

**升级前请退出所有实例，备份原件、转换结果和便携版的整个 `data` 文件夹。** v0.1.4 可能将原文件名中的 `{format}` 或 `{date}` 再次展开。例如转换 `report-{format}.pdf` 时，选择「覆盖」可能替换同目录的 `report-PDF.pdf`。旧版请改用「自动重命名」。升级无法恢复已丢失的文件。

- 批处理只展开命名规则中的占位符，保留原文件名中的花括号。选择「覆盖」仍可能替换同名旧结果。
- 网页整批下载结束、中断或取消时，程序会尝试清理本次生成的临时 ZIP。旧版遗留的临时包请在退出程序后逐一核对。
- Windows 安装器的文件版本与产品版本已补齐。

### 从 v0.1.3 升级

**从 v0.1.3 升级前，请退出所有实例，备份原件、结果和便携版的整个 `data` 文件夹。** 旧版单项重试可能启动其他等待任务，在「覆盖」模式下替换旧结果。清理或自动移除到期的网页任务时，旧版还可能删除任务目录中的其他文件。请把新版解压到新目录，确认需要保留的文件已另存后再处理旧队列。

- 单项「重试」会重新检查选中的文档。队列空闲时，其他等待任务不会随之启动。
- 清理网页任务会保留同目录其他文件及同一队列登记的其他输入。新程序会阻止两个实例同时接管同一队列。
- 窗口标题、命令行 `--version` 和两个 Windows 启动器的文件属性都能查看版本号。文字页转换失败时可在「设置」中点击「检查路径」。

### 同名文件如何处理

**使用 v0.1.2 时请注意**，批量选择「覆盖」可能把同一队列中的另一份输入 PDF 当成旧输出替换。升级前请改用「自动重命名」并备份原件。

- v0.1.3 在写入前检查同一队列中的输入路径。若输出与原件冲突，保留原件并用空闲编号另存结果。
- 普通旧输出和已移出队列的文件仍可能被「覆盖」替换。其他数据目录和独立命令行任务不共享队列保护。升级无法恢复已经被覆盖或删除的文件。
- 多个任务同时生成同名 PDF 时，选择「自动重命名」可以保留每份结果，选择「跳过」则保留先完成的文件。只有选择「覆盖」才允许替换已有结果。
- 输出目录不可写或被文件占用时，任务会标记为失败。更正目录后可以直接重试，无需重启程序。

## 下载（无需 Python）

Windows 64 位用户可直接下载已内置运行环境的便携包，**无需安装 Python**：

- [GitHub 便携包、安装程序与 SHA256SUMS.txt](https://github.com/borisxxz/caj2pdf-py/releases/tag/v0.2.0)
- [CNB 最新版本列表](https://cnb.cool/boris007/caj2pdf-py/-/releases)
- [v0.2.0 便携版](https://cnb.cool/boris007/caj2pdf-py/-/releases/download/v0.2.0/caj2pdf-py-0.2.0-win64-portable.zip)

解压后双击 `caj2pdf-gui.exe` 即可使用，命令行使用 `caj2pdf-py.exe`。便携版数据保存在同级 `.\data` 目录。删除解压文件夹前请先备份需要保留的文件。

下载后可在 PowerShell 中校验文件完整性：

```powershell
Get-FileHash .\caj2pdf-py-0.2.0-win64-portable.zip -Algorithm SHA256
```

将输出中的 `Hash` 与 CNB 发布说明或 GitHub 发布页的 `SHA256SUMS.txt` 中对应便携包的 SHA256 比较。程序未购买商业代码签名证书，Windows SmartScreen 可能提示“未知发布者”，请先核对哈希再决定是否运行。

> **v0.1.0 安装版用户请先备份。** 原版卸载程序会清理安装文件夹。若曾将论文、输出文件或其他个人文件放在其中，请先移到安装目录之外，再卸载或升级。便携版不使用卸载程序。v0.1.1 安装版改为只卸载程序文件，升级时旧版独有文件可能留在目录内。

便携包内附 `USER_GUIDE.md`，可离线查阅。源码仓库提供[使用与字体配置指南](https://github.com/borisxxz/caj2pdf-py/blob/v0.2.0/docs/USER_GUIDE.md)和[构建与发布流程](https://github.com/borisxxz/caj2pdf-py/blob/v0.2.0/docs/RELEASE.md)。

转换规则参照开源项目 caj2pdf-rust（MIT 许可）实现；版权声明与 MIT 许可条款见 `LICENSE`。
本项目不附带任何字体，也不附带任何样例文档。

**文字页转换失败时**，打开「设置」检查字体目录。留空会在需要时依次探测 `CAJ2PDF_FONT_DIRS` 预设、本机 CAJViewer 和[系统字体组合](https://github.com/borisxxz/caj2pdf-py/blob/v0.2.0/docs/USER_GUIDE.md#installed-fonts)。手动选择的目录优先，如已迁移机器，请清空旧路径再重试。图像页和普通 PDF 无需配置字体。

## Windows 成品与源码入口

对照上游 Rust [`v0.8.1` 的固定提交](https://github.com/rwv/caj2pdf-rust/tree/5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5)，保留 Python 的目录解析、PDF 增量写入、桌面和网页批处理、历史记录和重试。Windows、macOS 与 Linux 可自动配对系统字体，项目不随附字体。

Windows 便携包和安装程序提供桌面、网页批处理和命令行。解压便携包后可在该目录打开 PowerShell，运行 `.\caj2pdf-py.exe add-bookmarks 原稿.caj 无书签.pdf -o 带目录.pdf`。

[浏览器 WebAssembly 演示](https://github.com/borisxxz/caj2pdf-py/tree/v0.2.0/wasm)和 [Node.js 示例](https://github.com/borisxxz/caj2pdf-py/tree/v0.2.0/node)单独随源码提供，Windows 包不包含这两个示例。两者共用需自行构建的本地模块。遇到 HN-B 和 C8 原生文字页时，浏览器可手动选字体，Node 命令行可用 `--font-cjk` 和 `--font-latin` 指定有权嵌入的本地字体。更新前构建过 `wasm/pkg/` 的用户请重新生成整包。详见[上游功能对照和验证方法](https://github.com/borisxxz/caj2pdf-py/blob/v0.2.0/docs/UPSTREAM.md)。

### 如何使用当前源码

从源码运行时，请准备 Python 3.11 或更高版本和 uv，取得 `v0.2.0` 源码后，在含 `pyproject.toml` 和 `uv.lock` 的目录运行以下命令。首次安装依赖需要联网或预先准备依赖缓存。已有源码环境在更新代码后也请重新执行 `uv sync --locked`。

```powershell
uv sync --locked
uv run --locked python -m caj2pdf_py convert --help
uv run python -m caj2pdf_py 论文.caj
uv run python -m caj2pdf_py add-bookmarks 原稿.caj 无书签.pdf -o 带目录.pdf
```

- 省略 `convert` 时默认在输入旁生成同名 `.pdf`，输入为 PDF 时请另指定输出路径。显式 `convert` 仍要求 `-o`。支持 `-o文件名`、`-o=文件名` 和 `-qo文件名`。
- 转换时在终端的标准错误流显示输入读取进度，自动配对系统字体时另报所选文件、字体名称和集合索引。`-q` / `--quiet` 可关闭这两类提示，警告和错误仍会显示。`--no-bundled-fonts` 保留为兼容参数，Python 只使用外部字体。
- 补书签时，请确认 CAJ 和目标 PDF 页序一致。缺少书签、已有目录或引用页超出范围时拒绝写出。两个输入中至多一个可用 `-` 从标准输入读取。
- 两个命令均可用 `-o -` 输出到二进制管道，先在临时目录暂存完整 PDF。请用能无损传输字节的管道，勿将输出重定向到原件，外壳可能在程序启动前截断文件。日常建议使用 `-o 输出.pdf`，默认即便有其他进程同时创建目标也不会覆盖。
- 窄屏下队列和详情纵向排列，点击或用键盘选择文件以查看完整信息。筛选条件与文件名都可用 Tab 定位，按 Enter 或空格选择。

## 转换文档（convert 命令）

`uv run python -m caj2pdf_py convert INPUT -o OUTPUT [--fonts PATH] [--font-<role> FILE[#N]] [--font-embedding subset|full] [--no-system-fonts] [--no-bundled-fonts] [--no-bookmarks] [--allow-damaged] [--ttkn-response-file FILE] [-f|--force] [-q|--quiet]` 将受支持的文档流式转换为 PDF（`INPUT` 为 `-` 时从标准输入读取）。

- `-o, --output FILE`：目标 PDF 路径（先写入同目录 `.caj2pdf.tmp` 临时文件，`fsync` 并复检同文件保护后原子提交）。
- `--fonts, --font-dir PATH`：为 C8/HN-B 原生文字页指定外部字体目录（支持 CAJViewer `Resource\cajfonts` 目录或 `cjk.*`/`latin.*` 角色目录）或已校验的外置 `caj2pdf-fonts-v1.bin` 包；若未指定且未开启 `--no-system-fonts`，会自动探测 `CAJ2PDF_FONT_DIRS` 环境变量与本机已安装的完整 CAJViewer `Resource\cajfonts` 目录，未发现预设再尝试配对已安装的中英文字体。所有已打开字体文件同样受防覆盖保护（即使指定 `--force`）。
- `--font-<role> FILE[#N]`：单独指定 11 个字体角色（`cjk`、`latin`、`alternate-latin`、`decoration`、`symbols`、`latin-state3`、`latin-state28`、`latin-state31`、`cjk-sans`、`cjk-kai`、`cjk-system`），支持 `FILE#N` 集合面索引语法（若存在同名含 `#数字` 的字面文件则优先直接打开）。
- `--font-embedding subset|full`：字体嵌入模式；命令行与批处理默认 `subset`（纯 Python 子集化，单篇约 300 KB），指定 `full` 可完整嵌入 TrueType 字体程序（TTC 自动重打包并剔除 `DSIG`）。另支持 `--font-glyph ROLE:CHAR=GLYPH`、`--decoration-char`、`--decoration-glyph`、`--decoration-font-identity`、`--symbol-glyph`、`--symbol-font-identity` 高级映射选项。
- `--no-system-fonts`：禁用 `CAJ2PDF_FONT_DIRS`、CAJViewer 与系统字体自动探测。
- `--no-bookmarks`：不写入书签目录（同时消除 C8/HN-B 未验证书签警告）。
- `--allow-damaged`：遇到无法无损修复的损坏 CAJ 页面时，以保留页尺寸/旋转的空白页替代并继续输出；若替换了至少一页，向标准错误逐页输出告警并以退出码 **`3`** 结束（默认关闭，严格模式报错且不写出目标文件）。
- `--ttkn-response-file FILE`：从指定文件读取区分大小写的 32 位十六进制 ASCII TTKN 响应串，用于解密已测量的 TTKN 加密 PDF（不访问网络；拒绝 `-` 与空路径；响应内容不会出现在错误信息中；同步保护该文件不被 `--output` 覆盖）。
- `-f, --force`：允许覆盖已存在的输出文件（默认拒绝覆盖，含悬空符号链接；即使指定 `--force` 也拒绝覆盖与输入、响应文件或已打开字体相同的文件）。

当前版本为 `0.2.0`，已完成全部 0–8 阶段，支持以下文档格式。
- **CAJ（`CAJ\0`）文档**：页表与 308 字节 GB18030 目录严格校验、无头 PDF 片段流式扫描与经典 xref 重建、缺失 `/Pages` 树合成（无 `/MediaBox` 时对齐 CAJViewer 使用 Letter `[0 0 612 792]` 兜底）、全部已测量无损损坏修复（`epilogue`、`empty_form`、`orphan`、`catalog_recovery`、`pattern_matrix`、`source_path`、`stream_substitution`、`link_repair` 及跨行前缀/间接 `/Length` 重试），以及 `--allow-damaged` 空白页兜底。
- **PDF 文档**：结构校验、纯净 PDF 逐字节原样复制、尾部 `WebFastLoad*` 元数据剥离、已测量重复 `/MediaBox` / `stream\r` / 孤立间隙 / 过期 `/Parent` / 目录链表 / 等价透明度资源 / 嵌套空 Form 增量修复，以及基于显式响应串的 **TTKN 加密 PDF** 流式解密。
- **KDH 文档**：头部签名与版本校验、偏移 `254` 起 6 字节循环异或（`FZHMEI`）按需解码、有界 `startxref`/`%%EOF` 定位与完整 PDF 校验修复。
- **HN（HN-A / HN-B）与 C8 文档**
  - 图像型页面：Type-0 JBIG1 黑白图像、Type-1/Type-2 JPEG 图像、Type-3 JBIG2 图像、HN-A 书签导入与 C8 `CNKI_DOI`/`CNKI_URL` 元数据（传入外部字体时输出保持逐字节一致）。
  - 原生文字页（C8 模式 2 与 HN-B 模式 0/2）：接入外部 OpenType/TrueType/TTC/CFF1 字体，生成可选择/可复制的 `Type0`/`ToUnicode` PDF 文字层、内联图像（含 `bilevel_overlay` 正片叠底）、矢量细线/根号折线/装饰花边与 **C8 URI 可点击链接注释**（若出现私用区视觉替代字形，向标准错误输出警告并在 `ActualText` 中保留原始码位，退出码仍为 `0`）。
  - HN-B 模式 0 支持部分纯文字页，暂不支持原生图文混排。模式 0、2 以外的 HN-B 文档只要有一页声明了文字记录，就会停止转换，避免只保留图片。
  - 直接调用 Python 的 `convert()` 处理原生文字时，需用 `ConvertOptions.fonts` 提供字体。若旧结果缺字，请保留原件，确认模式受支持后重新转换。

## 从源码构建 Windows 便携包

运行一键构建脚本生成免安装便携压缩包（需已安装 `uv`；产物输出至 `dist/`，自动校验零字体与零样例夹带）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build_windows.ps1 -Clean -SkipInstaller
```

- `caj2pdf-py-<版本>-win64-portable.zip`：免安装便携包（含 `portable.flag`，数据保存在同级 `.\data`）。
- 双启动器共享同一 `_internal/` 运行时：`caj2pdf-gui.exe`（无黑框桌面窗口）与 `caj2pdf-py.exe`（命令行 / `web` 服务）。

发布时只上传便携包；完整流程见 `docs/RELEASE.md`。

## 图形界面与批处理（gui / web 命令）

- 桌面窗口模式：`uv run python -m caj2pdf_py gui`
- 浏览器服务模式：`uv run python -m caj2pdf_py web [--host 127.0.0.1] [--port 8765] [--password 访问口令]`

支持批量添加文件或文件夹、自动识别文档格式与页数、SQLite 本地队列持久化、暂停/取消/失败重试、输出命名与重名策略、损坏 CAJ 页空白替代开关（`--allow-damaged`）、转换告警日志记录、深浅色主题切换，以及局域网访问口令、上传大小上限和文件保留天数控制。浏览器模式下支持带口令鉴权的单文件下载（保留中文文件名）与「打包下载全部 PDF (.zip)」（自动重名消歧并清理临时压缩包）。

## 检查文档（inspect 命令）

`python -m caj2pdf_py inspect INPUT [--json] [--bookmarks] [--pages]` 把文档的基本信息写到标准输出：
格式、HN/C8 文档的变体（HN-A、HN-B、C8）和页数，以及 HN-A 文档是否有目录、书签的数量。
`INPUT` 是文件路径，`-` 表示从标准输入读取。

- `--json`：输出一个紧凑的 JSON 对象（`schema_version` 为 1），字段顺序固定，适合脚本处理；未知的值用 `null` 表示。
- `--bookmarks`：列出 CAJ 与 HN-A 文档书签的层级和目标页码；其他格式报告为无法列出。不加这个选项时只统计书签数量。
- `--pages`：附加结构报告，用来诊断无法转换的文档。对 HN/C8 文档给出页面索引的布局和每页的文本跨度、
  图像记录（只有类型和位置，不含图像内容）与文本框架；对 KDH 文档给出开头的签名；其他格式报告为不可用。
  它不包含文档文字、标题或像素。

当前版本支持 `PDF`、`CAJ`、`KDH`、`HN`（HN-A/HN-B）与 `C8` 文档的转换（原生文字页需外部字体）：`PDF`、`CAJ` 与 `KDH` 的 `conversion_supported` 为 `true`、文本报告显示 `Conversion: supported`；`HN` 与 `C8` 的 `conversion_supported` 为 `true`、文本报告显示 `Conversion: experimental`（均不含 `unsupported_reason`）；其余格式（`NH`、`TEB`、`CAA`）的 `conversion_supported` 仍为 `false`、`Conversion:` 显示 `not supported`，并带 `unsupported_reason`（CAA 为 `target-descriptor`，其余为 `not-implemented`）。

CAJ 文档读取并严格校验页表与 308 字节 GB18030 目录，报告 `page_count`、`has_outline`、`bookmark_count` 及（启用 `--bookmarks` 时）完整书签树。PDF 与 KDH 文档会通过 `PdfIndex` 索引并校验结构，报告 `page_count` 和 `has_outline`（不列出书签条目；KDH 在 `--pages` 下若签名不受支持则直接报告签名而不报错）。HN 和 C8 文档会读取容器结构，因此能报告变体、页数和每页的图像记录位置；但只有 HN-A 文档的目录会被读取和校验。C8 和 HN-B 文档的目录不读取，它们的 `has_outline`、`bookmark_count` 和 `bookmarks` 报告为 `null`（未知），而不是“没有目录”。NH、TEB、CAA 仅报告格式，页数和目录报告为未知（`null`）。

退出码：0 表示成功（包括 `--help` 和 `--version`），3 表示 `--allow-damaged` 替换了至少一个损坏 CAJ 页，1 表示读取失败、文件损坏或无法识别，2 表示参数错误。
错误信息写入标准错误，格式为 `caj2pdf: error: ...`。
报告以 UTF-8 字节写入标准输出，重定向到文件时不依赖控制台的代码页。

HN-A 书签的缺陷（例如标题无法解码、目标页超出范围）不会使命令失败，而是计入报告中的 `outline_warnings`，
并在标准错误上给出 `caj2pdf: warning: ...` 警告。最多逐条列出 16 处缺陷，其余的用一行
`caj2pdf: warning: N more HN-A bookmark defects were not listed` 汇总。

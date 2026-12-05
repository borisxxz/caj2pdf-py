# caj2pdf-py

用 Python 把知网下载的 CAJ、HN、KDH、C8 等文档转换成 PDF，支持批处理和图形界面。

项目正在按阶段实施，当前的进度和用法见 `PROGRESS.md`。

转换规则参照开源项目 caj2pdf-rust（MIT 许可）实现；版权声明与 MIT 许可条款见 `LICENSE`。
本项目不附带任何字体，也不附带任何样例文档。

## 转换文档（convert 命令）

`uv run python -m caj2pdf_py convert INPUT -o OUTPUT [--no-bookmarks] [-f|--force]` 将受支持的文档流式转换为 PDF 1.7（`INPUT` 为 `-` 时从标准输入读取）。

- `-o, --output FILE`：目标 PDF 路径（先写入同目录 `.caj2pdf.tmp` 临时文件，成功后原子重命名）。
- `--no-bookmarks`：不写入书签目录（同时消除 C8/HN-B 未验证书签警告）。
- `-f, --force`：允许覆盖已存在的输出文件（默认拒绝覆盖；即使指定 `--force` 也拒绝覆盖与输入相同的文件）。

当前阶段（阶段 3）支持**图像型 HN（HN-A）与 C8 文档**（含 Type-0 JBIG1 黑白图像、Type-1/Type-2 JPEG 图像、HN-A 书签导入与 C8 `CNKI_DOI`/`CNKI_URL` 元数据）。含 Type-3 JBIG2 图像的文档（阶段 4）、PDF/KDH（阶段 5）、CAJ（阶段 6）及 C8/HN-B 原生文字页（阶段 7）将在后续阶段陆续接入。

## 图形界面与批处理（gui / web 命令）

- 桌面窗口模式：`uv run python -m caj2pdf_py gui`
- 浏览器服务模式：`uv run python -m caj2pdf_py web [--host 127.0.0.1] [--port 8765] [--password 访问口令]`

支持批量添加文件或文件夹、自动识别文档格式与页数、SQLite 本地队列持久化、暂停/取消/失败重试、输出命名与重名策略、深浅色主题切换，以及局域网访问口令、上传大小上限和文件保留天数控制。

## 检查文档（inspect 命令）

`python -m caj2pdf_py inspect INPUT [--json] [--bookmarks] [--pages]` 把文档的基本信息写到标准输出：
格式、HN/C8 文档的变体（HN-A、HN-B、C8）和页数，以及 HN-A 文档是否有目录、书签的数量。
`INPUT` 是文件路径，`-` 表示从标准输入读取。

- `--json`：输出一个紧凑的 JSON 对象（`schema_version` 为 1），字段顺序固定，适合脚本处理；未知的值用 `null` 表示。
- `--bookmarks`：列出 HN-A 文档书签的层级和目标页码；其他格式报告为无法列出。不加这个选项时只统计 HN-A 文档的书签数量。
- `--pages`：附加结构报告，用来诊断无法转换的文档。对 HN/C8 文档给出页面索引的布局和每页的文本跨度、
  图像记录（只有类型和位置，不含图像内容）与文本框架；对 KDH 文档给出开头的签名；其他格式报告为不可用。
  它不包含文档文字、标题或像素。

当前版本支持图像型 HN 和 C8 文档的转换：对 `HN` 和 `C8`，`conversion_supported` 为 `true`、文本报告显示 `Conversion: experimental`（JSON 不含 `unsupported_reason`）；其余格式（`PDF`、`CAJ`、`KDH`、`NH`、`TEB`、`CAA`）的 `conversion_supported` 仍为 `false`、`Conversion:` 显示 `not supported`，并带 `unsupported_reason`（CAA 为 `target-descriptor`，其余为 `not-implemented`）。

HN 和 C8 文档会读取容器结构，因此能报告变体、页数和每页的图像记录位置；但只有 HN-A 文档的目录会被读取和校验。
C8 和 HN-B 文档的目录不读取，它们的 `has_outline`、`bookmark_count` 和 `bookmarks` 报告为 `null`（未知），
而不是“没有目录”。PDF、CAJ、KDH 只能识别出格式，页数和目录报告为未知（`null`）。

退出码：0 表示成功（包括 `--help` 和 `--version`），1 表示读取失败、文件损坏或无法识别，2 表示参数错误。
错误信息写入标准错误，格式为 `caj2pdf: error: ...`。
报告以 UTF-8 字节写入标准输出，重定向到文件时不依赖控制台的代码页。

HN-A 书签的缺陷（例如标题无法解码、目标页超出范围）不会使命令失败，而是计入报告中的 `outline_warnings`，
并在标准错误上给出 `caj2pdf: warning: ...` 警告。最多逐条列出 16 处缺陷，其余的用一行
`caj2pdf: warning: N more HN-A bookmark defects were not listed` 汇总。

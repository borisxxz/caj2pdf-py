# 进度记录

本文件记录 caj2pdf-py 的实施进度。完整的交接说明（背景、约定、遗留事项、后续计划）见 `HANDOVER.md`。

## 本机配置

- 虚拟环境 `.venv`（Python 3.11），用 uv 管理；软件包来源为清华镜像，配置在 `pyproject.toml` 中。
- 参考项目是开源的 caj2pdf-rust（v0.8.1），本机路径写在 `local_paths.json` 里。这个文件已被 Git 忽略。
- 真实样本是一个公开的样例收集仓库在本机的副本，已固定在 `D:\tem\2\caj2pdf-samples`，路径写在 `local_paths.json` 里。
- 也可以用环境变量 `CAJ2PDF_RUST_REPO`、`CAJ2PDF_SAMPLES_DIR` 覆盖这两个路径。

## 常用命令

```text
uv run python -m caj2pdf_py convert INPUT -o OUTPUT [--no-bookmarks] [-f|--force]  转换文档为 PDF
uv run python -m caj2pdf_py gui                                    启动桌面窗口界面（pywebview + NiceGUI）
uv run python -m caj2pdf_py web [--port 8765] [--password 口令]    启动浏览器界面服务
uv run python -m caj2pdf_py inspect 文件路径 [--json] [--bookmarks] [--pages]   检查一个文档
uv run pytest -q                                  快速测试（约 45 秒）
uv run pytest -m full -q tests/acceptance/test_stage3_convert.py  17 份 HN-A/C8 样本完整转换验收（约 5 分钟）
uv run pytest -m full -q tests/acceptance/test_jbig1_oracle.py    1,400 张黑白图像的完整验收（约 32 秒）
uv run pytest -m full -q tests/unit/test_hnc8_jpeg.py             JPEG 扫描的完整比对（约 30 秒）
uv run pytest -m full -q                           全部完整测试（含 27 个模糊测试，需要几个小时）
uv run ruff check .                                代码规范检查
uv run mypy                                        类型检查
uv run python tests/benchmarks/bench_jbig1.py      解码速度基准
```

## 阶段 0：准备和性能验证

状态：已完成（2026-12-05）。

- 环境：Python 3.11、numpy、numba，以及 NiceGUI、pywebview、fontTools、cryptography 等依赖。
- 已实现的模块（`src/caj2pdf_py/core/`）：`qm_states.py`（T.82 状态表）、`qm.py`（算术解码器的纯 Python 参照实现）、
  `_jbig1_kernel.py`（同样规则的 numba 内核）、`jbig1.py`（黑白图像的文件头检查、行解码入口、两个哈希值）。
- 验收结果：27 份样本中的 1,400 张黑白图像，两种哈希全部与参考项目的记录一致；
  最大的图像（2481×3509 像素）解码约 0.35 秒，计划中的门槛是 5 秒。

## 阶段 1：基础模块、格式识别和文件检查

状态：已完成（2026-12-05）。

- 新增的模块：
  - `core/error.py`、`limits.py`、`iosrc.py`：错误模型、资源上限、按位置读取的接口和取消信号。
  - `core/detect.py`：格式识别。
  - `core/hnc8/`：HN/C8 文件结构（`container.py`）、HN-A 目录（`outline.py`）、文字段结构检查（`structure.py`）、
    JPEG 元数据（`jpeg.py`）、C8 附加信息（`appinfo.py`）。
  - `core/inspect.py`、`core/bookmarks.py`、`cli.py`：检查操作和命令行 `inspect`。
- 验收结果（与计划的对照）：
  - 56 份样本的格式全部与 `matrix.json` 一致。
  - 27 份 HN/C8 样本的页数全部一致；变体为 HN-A 19 份、HN-B 3 份、C8 5 份。
  - 19 份 HN-A 样本的书签数全部一致。
  - 找到的黑白图像 1,400 条、JPEG 1,085 条，数量和位置与两份清单逐条一致。
  - 计划中"56 份样本的页数一致"一条，其余 29 份（CAJ、KDH、PDF、TEB）在本阶段只核对了格式，
    页数要等阶段 5、6 实现对应的读取代码后补验。
- 质量检查：六个独立的审查对照参考代码逐行核对；模糊测试约 11 万个损坏输入没有出现崩溃；
  对源代码做 312 处故意改坏，306 处被测试发现。发现的问题均已处理。
- 测试：快速测试 683 个通过，另有 29 个标记为 `full` 的测试；`ruff` 和 `mypy` 无问题。

## 阶段 2：界面和批处理第一版

状态：已完成（2026-12-05，已通过用户检查点）。

- 基线整理：
  - 真实样本仓库已从临时目录迁至固定位置 `D:\tem\2\caj2pdf-samples` 并更新 `local_paths.json`。
  - 补齐 `LICENSE`（保留 caj2pdf-rust 的版权与 MIT 许可声明原文），修复 `FileSource.__init__` 异常分支句柄关闭，并为 Numba 内核启用 `nogil=True` 与按需延迟加载。
- 新增模块：
  - `batch/`：数据模型与本机 CAJViewer 字体目录自动探测（`models.py`）、输出路径模板与重名处理/原子临时文件管理（`naming.py`）、SQLite WAL 队列与日志持久化及异常退出自动恢复（`store.py`）、并发检查与转换调度引擎（`engine.py`）。
  - `ui/`：桌面与浏览器两种方式仅在文件获取（`intake.py`）和结果交付（`delivery.py`）两处分离；主界面（`app.py`）实现三栏式布局（队列筛选概览、任务列表、详情与日志面板 + 底部总进度条 + 设置弹窗 + 局域网访问口令门禁）。
  - `cli.py`：新增 `gui`（桌面窗口）和 `web`（浏览器服务）子命令，保留 `inspect` 全部原有行为。
- 验收结果：
  - 56 份真实样本入队后全部完成检查，准确显示格式、HN/C8 页数（27 份）与 HN-A 书签数（19 份），其余 29 份页数显示为“未知”，未实现转换的格式全部明确显示“暂不支持”。
  - 取消正在运行的任务后临时文件清理干净，无任何 `.tmp` 残留。
  - 关闭数据库并重新打开后，56 份任务状态、设置与日志完整恢复；未完成的运行态任务可自动恢复并清理残留临时文件。
  - 实测启动 `web` 服务验证主页面与局域网口令登录页渲染正常；`ruff`、`mypy`（28 个源文件）与快速测试全部通过。

## 阶段 3：图像形式的页面

状态：已完成（2026-12-06，待用户检查点抽检输出 PDF）。

- 已解决的遗留事项（对应 `HANDOVER.md` §8.1–8.3）：
  - 重构 `core/_jbig1_kernel.py` 与 `core/jbig1.py` 为按行流式 3 行缓冲 `Type0Decoder`（numba 路径与纯 Python 参照路径均在每行前检查 `Cancellation`，输出错误按 `Hnc8Stage.PDF` 分期，传入 `ContextBank` 在初始化时重置并在 `finish()` 回写）。
  - 从 `core/hnc8/structure.py` 正式拆出 `core/hnc8/inflate.py`（`ExactInflate` / 精确长度与尾部字节校验）与 `core/hnc8/text.py`（坐标记录、`8003` 页尺寸、`0xd300`/`0xc000` 标记解码与多区域单 JPEG 处理），清理约 740 行临时代码。
- 新增与接入模块：
  - `core/pdf/`（`types.py`、`xref.py`、`writer.py`、`outline.py`、`document.py`）：流式 PDF 1.7 写出器（3 层 256 叉 `/Pages` 树、Annex C 上限校验、密/疏 xref、`BilevelImageWriter` DIB 填充裁剪与 Flate 压缩、JPEG `/DCTDecode` 透传与 YCbCr `/ColorTransform 1`、UTF-16BE 十六进制书签与 `/Info` 写出）。
  - `core/hnc8/placement.py` 与 `core/hnc8/compose.py`：经验几何坐标（`72/742` 与 `72/300`）、页级 preflight 准入、重复图像描述符逐字节校验（`duplicate_of` 去重绘制）、Type-0/Type-1 顶行优先翻转与 Type-2 JPEG 底行优先保持、HN-A `/XYZ null null null` 书签导入、C8 `/Info`（`CNKI_DOI`/`CNKI_URL`）。
  - `core/convert.py`、`core/inspect.py`（`CONVERTIBLE_FORMATS = {HN, C8}`）、`cli.py`（新增 `convert INPUT -o OUTPUT [--no-bookmarks] [-f|--force]`，原子 `.caj2pdf.tmp` 落盘与默认防覆盖/防同文件覆盖）、`batch/engine.py`（`default_converter` 接入真实转换并映射 `UNSUPPORTED_FORMAT` 至 `UNSUPPORTED`）。
- 验收与复核结果：
  - 1,400 张真实 Type-0 JBIG1 图像完整流式验收（`test_jbig1_oracle.py -m full`）双 SHA-256 全部一致（31.95 秒）。
  - 1,085 张 JPEG 元数据与清单逐条一致。
  - 17 份不含 JBIG2 的图像样本（16 份 HN-A + 1 份 C8 `issue-33/test1.caj`，共 1,467 页）全量转换验收通过，`pypdf` 与 `pypdfium2` 校验页数、`/MediaBox`（误差 ≤ 0.1 pt）及 HN-A 书签数全部精确一致；目视渲染抽检 `discussion-issue-1/a.caj`（第 1、10 页）与 `issue-33/test1.caj`（第 1 页）方向、对齐与色彩均正常。
  - 独立 Rust 对照复核发现并修复 9 项一致性差异（`compose.py` preflight 顺序与每页分配准入、`/Info` 键尾部 `\n` 拒绝、0 页 PDF 拒绝、`require_qm_table` 改为 `Malformed`、4 处错误偏移量、`convert.py` 移除无字体时的额外 `uses_native_text` 扫描并复用 `refused()`、`Type0Decoder` numba 路径重置并回写 `ContextBank`、负数 JPEG 长度拒绝），并补齐回归单测。
  - 修复后复验：`ruff check .` 全通过、`mypy`（39 个源文件）0 问题、默认快速测试 **723 通过**（30 个 `@pytest.mark.full` 跳过，含代表性 C8 `issue-33/test1.caj` 与 HN-A `issue-47/` 转换及 CLI/批处理真实转换测试），全部 10 份延后样本（4 份 JBIG2 + 6 份原生文本）复验均按 `caj2pdf-rust` 无字体路径精确报错（9 份 `UnsupportedFormatError`，`issue-66` 报 `MalformedError: unsupported compressed text header`）。（注：全量 17 份 1,467 页测试在最后一次 9 项小修复前已完整跑通，修复后仅复跑了其中 2 份代表样本与全部 10 份延后样本。）

## 留到后续阶段处理的事项

详细的说明见 `HANDOVER.md` 第 8 节。

- `core/hnc8/structure.py` 中仍保留原生文本记录（`native.rs`）的临时框架解析代码，待阶段 7 建立正式原生文本模块后替换。
- Type-3 JBIG2 图像尚未实现（阶段 4，影响 4 份 HN/C8 样本）。
- PDF、CAJ、KDH 还没有读取和转换代码（阶段 5、6）：`inspect` 对它们只报告格式，页数和目录为未知。
- C8 / HN-B 原生文字页与 C8 URI 链接尚未实现（阶段 7，影响 6 份 HN/C8 样本；本机已检测到 `CAJViewer9.0/Resource/cajfonts` 全部 9 个 `HG*_CNKI` 字体与 Windows 系统字体）。
- 压缩数据损坏时，报错的位置和具体原因可能与参考项目不同（使用了不同的解码库）。
- `pyproject.toml` 的作者字段保留现有配置（`Boris007 <450118331@qq.com>`）。

## 下一步

1. **阶段 3 检查点**：用户抽检生成的 HN-A / C8 PDF（打开方式、清晰度、页面尺寸与书签）。
2. **阶段 4**：JBIG2（Type-3）图像解码，补齐剩余 4 份图像型 HN/C8 样本。

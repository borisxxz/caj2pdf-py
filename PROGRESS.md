# 进度记录

> 本文记录早期开发阶段，背景和验收约定见[历史交接材料](HANDOVER.md)。当前进展、复验方法和下一步统一记录在[项目交接](项目交接.md)。

## 本机配置

- 虚拟环境 `.venv`（Python 3.11），用 uv 管理；软件包来源为清华镜像，配置在 `pyproject.toml` 中。
- 参考项目是开源的 caj2pdf-rust（v0.8.1），本机路径写在 `local_paths.json` 里。这个文件已被 Git 忽略。
- 真实样本是一个公开的样例收集仓库在本机的副本，已固定在 `D:\tem\2\caj2pdf-samples`，路径写在 `local_paths.json` 里。
- 也可以用环境变量 `CAJ2PDF_RUST_REPO`、`CAJ2PDF_SAMPLES_DIR` 覆盖这两个路径。

## 常用命令

```text
uv run python -m caj2pdf_py convert INPUT -o OUTPUT [--fonts DIR_OR_PACK] [--font-<role> FILE[#N]] [--font-embedding subset|full] [--no-system-fonts] [--no-bookmarks] [--allow-damaged] [--ttkn-response-file FILE] [-f|--force]  转换文档为 PDF
uv run python -m caj2pdf_py gui                                    启动桌面窗口界面（pywebview + NiceGUI）
uv run python -m caj2pdf_py web [--port 8765] [--password 口令]    启动浏览器界面服务
uv run python -m caj2pdf_py inspect 文件路径 [--json] [--bookmarks] [--pages]   检查一个文档
uv run pytest -q                                  快速测试（约 77 秒）
uv run pytest -m full -q tests/acceptance/test_stage7_native_text.py  6 份原生文字页（C8/HN-B）+ 2 份图像型 C8 完整验收（约 16 秒，需本机 CAJViewer 字体）
uv run pytest -m full -q tests/acceptance/test_stage3_convert.py  21 份 HN-A/C8 图像样本完整转换验收（约 8 分钟；单跑 4 份 JBIG2 约 3 分钟）
uv run pytest -m full -q tests/acceptance/test_jbig1_oracle.py    1,400 张黑白图像的完整验收（约 32 秒）
uv run pytest -m full -q tests/unit/test_hnc8_jpeg.py             JPEG 扫描的完整比对（约 30 秒）
uv run pytest -m full -q                           全部完整测试（含 27 个模糊测试，需要几个小时）
uv run ruff check .                                代码规范检查
uv run mypy                                        类型检查
uv run python tests/benchmarks/bench_jbig1.py      解码速度基准
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build_windows.ps1 -Clean  构建 Windows 便携 zip 与安装包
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

状态：已完成（2026-12-06，已通过用户检查点，提交 `679cfa0`）。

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

## 阶段 4：JBIG2（Type-3）图像

状态：已完成（2026-12-06）。

- 新增模块：
  - `core/jbig2/`（18 个源文件）：
    - 段头与目录：`cursor.py`、`framing.py`（`SegmentHeader`/`SegmentSpan`/`SymbolDescriptor`）、`directory.py`（图校验、重复段/引用、表数量 4/8 上限、中间段单用户与保留位过期）、`page_info.py`（19 字节页信息与像素/内存/输出上限）。
    - 算术解码：`mq_standard.py`（T.88 Table E.1 全部 47 个状态）、`mq.py`（`bytearray` 上下文银行 + 零拷贝 NumPy 视图、`FF` 字节填充与 `FF AC` 终止对）、`integer.py`（Annex A.2 13 组 512 槽整数解码与 38 决策上限）、`iaid.py`（Annex A.3 固定宽度 IAID 与符号索引校验）。
    - 像素区域与 Numba 加速：`_jbig2_kernel.py`（延迟加载 `@njit(cache=True, nogil=True)` 模板 2 通用与模板 1 精化单行内核）、`generic.py`（3 行流式模板 2 通用区域解码，每行检查取消）、`refinement.py`（模板 1 Figure 13 精化解码与 3 槽欧氏行缓存，`REFERENCE_OUTPUT` 自引用）。
    - 符号字典与文字区域：`dictionary.py`（直接模板 2 `0x0800`、单引用精化 `0x1802` 与 HN/C8 2 字节空字典 `decode_hnc8`）、`text.py`（文字区域头、`SBDSOFFSET` 5 位有符号扩展、`TextHeaderPolicy`/`TextHeaderAnomaly`）、`text_instances.py`（拉式实例解码、负奇数 `// 2` 向下取整与 32 位有符号坐标校验）、`text_composer.py`（行级大端位偏移 blit，覆盖 `OR`/`AND`/`XOR`/`XNOR` 四算子与裁剪/填充掩码）。
    - 页档案与合成：`page_profile.py`（5 段全页 OR 拓扑校验）、`page_compose.py`（`PageOrSink` arming 校验、按块大端整数 OR 与填充零位校验）。
  - `core/hnc8/type3_image.py`：48 字节 DIB 外壳校验、5 段文字+通用与 2 段纯通用两种 HN/C8 档案预检、准备与 Flate 黑白 XObject 写出，`Type3Stage` 分期定位并剥离 `PageOrSink` 的页内偏移。
  - `core/hnc8/compose.py` 与 `core/convert.py`：接入 `record_type == 3`（顶行优先 CTM 翻转、复用 `Type3Stores`、重复描述符继承 `type3_text_header_anomaly`）；底层 `ComposeOptions.text_header_policy` 默认 `STRICT`，顶层 `ConvertOptions.text_header_policy` 对齐参考项目默认 `HNC8_UNUSED_REFINEMENT_TEMPLATE`。
- 验收与复核结果：
  - 全部 **4 份真实 JBIG2 样本（共 435 页、428 张唯一 Type-3 图像 + 117 处逐字节校验去重描述符 = 545 条记录、239 条书签 0 缺陷）** 转换通过，总耗时 **2 分 54 秒**（平均约 0.38 秒/页），`pypdf` 与 `pypdfium2` 校验页数、书签数与 `/MediaBox`（最大误差 `0.00000 pt`）全部精确一致：
    - `issue-58`（C8，4 页，`t3=4`，0.37 MB，1.83s）
    - `issue-43`（HN-A，109 页，42 书签，`t0=3 jpg=6 t3=105`，10.72 MB，43.60s）
    - `pull-72`（HN-A，159 页，101 书签，`jpg=71 t3=158`，17.14 MB，64.40s）
    - `issue-76`（HN-A，163 页，96 书签，`jpg=49 t3=161`，18.51 MB，62.19s）
  - 另单独解码通过 `issue-66`（原生 C8，阶段 7）内嵌的唯一 1 张 Type-3 图像（`848×251`），全库 **546 / 546 张 Type-3 记录全部零错误解码**；叠加阶段 3 的 17 份样本，**19 / 19 份 HN-A 与 2 / 2 份图像型 C8（共 21 份）均已支持转换**。
  - 目视抽检渲染图：`issue-58.pdf` 第 1 页与 `issue-76.pdf` 第 1、20 页（彩色封面 + JBIG2 正文页眉与中英文混排）均正立清晰无错位。
  - 独立 Rust 对照复核逐模块确认 47 条 `STANDARD_STATES`、MQ/整数/IAID、模板 1/2 及 Numba 内核、blit 与 2/5 段档案一致性；仅发现并修复 1 处中优先级差异（重复 Type-3 描述符复制 `type3_text_header_anomaly`）及 4 处防御性细节（`decode_template2_row_mq` numba 上下文边界校验、负 `SegmentSpan.offset`、`SymbolDictionaryDecoder` 防重复 `decode()`、`cursor.py`/`page_info.py` 转换裸 `OSError`）。
  - 修复后复验：`ruff check .` 全通过、`mypy`（58 个源文件）0 问题、默认快速测试 **753 通过**（31 个 `@pytest.mark.full` 跳过，43.91s，含快速代表性样本 `issue-33/test1.caj`、`issue-58/` 与 `issue-47/`）。（注：其余 3 份大篇幅 JBIG2 样本 431 页在最后 1 处重复描述符 anomaly 传播等微小修复前已完整跑通，修复后复跑了 `issue-58/` 与全量 753 个单测/验收测试含新增重复描述符回归测试。）

## 阶段 5：PDF 读入、KDH 解封装与 TTKN 加密 PDF

状态：已完成（2026-12-06，已通过用户检查点，提交 `5910268`）。

- 新增与更新模块：
  - `core/pdf/types.py`、`core/pdf/page_walk.py`：PDF 定位错误辅助（`pdf_error`、`ambiguous_repair`、`is_pdf_problem`、`is_malformed_pdf`、`pdf_range`）、倍增容量模拟 `BoundedCapacity` / `BoundedList` 与深度优先 `/Pages` 页树遍历器 `PageWalk`。
  - `core/pdf/input/`：
    - `parser.py`：有界字节级 PDF 语法解析器（对象头、字典/数组/字符串/名转义、嵌套深度 64、字典项 65,536、单对象引用 262,144 上限、`/Resources/ExtGState` 单重复候选、`/ID` 首串、`/GoTo` 与 `/XYZ` 目标解析）。
    - `footer.py`：EOF 后已测量 `WebFastLoad*` / GB2312 `FileProperty-Package` / UTF-8 BOM `FileProperty` / 定长 zlib `APPINFOSIGN` 与 16 字节块填充识别（保留关键字歧义守卫）。
    - `index.py`：`PdfIndex` 与 `Reader`（PDF 1.0–1.7 头校验、有界 64 KiB 尾部扫描、经典 xref 表与 Flate + PNG Up `/Predictor 12` xref 流、全量对象校验、页面树 `/Count`/`/Parent`/`/MediaBox`/`/Contents` 校验、目录树校验与缺 `/Prev`/末后代 `/Last` 修复、重复相同 `/MediaBox` 修复、过期 `/Parent` 修复、孤立间隙 `parse_orphan_gap` 与活对象前缀补丁、`stream\r` 分隔符补丁、线性化目录增量修订）。
    - `object_stream.py`：直接 `/Length` Flate `/ObjStm` 解包、成员校验与 `/Extends` 环检测。
    - `named_destinations.py`：PDF 字节串解码 `name_bytes` 与 `/Names/Dests` 名称树校验和二分查找。
    - `resource_repair.py`：精确 64 位小数透明度比较 `opacity` 与等价重复 `/Resources/ExtGState` 修复。
    - `empty_form.py`：索引路径嵌套空 `/Form` 恢复 `recover_indexed_empty_form`（CAJ 碎片路径 `candidate` 留待阶段 6）。
    - `ttkn/`（`__init__.py`、`crypto.py`、`wrapper.py`、`source.py`）：`TtknResponse`（32 字节区分大小写 ASCII 十六进制，脱敏 `repr`/`str`，可变缓冲清零）、严格防 XXE/DTD/实体展开的原始字节跨度 XML 扫描器、AES-256-CBC 解包（`WRAPPING_IV = b"200CFC8299B84aa9"`）、SHA-256 原始 XML 哈希与 SHA-1+`AppendCA` 文件密钥派生、标准 PDF AESV2（MD5+`sAlT` + AES-128-CBC PKCS#7）按需 8 KiB 分块解密只读视图 `_PlaintextView` 与 `convert_ttkn`（零网络访问）。
  - `core/pdf/append.py`、`outline.py`、`writer.py`：`copy_pdf`、`copy_pdf_range`、`PdfOutlineAppender`（纯净 PDF 逐字节原样复制；增量修订写出稀疏 xref 与 FNV-128 更新第二 `/ID`；跨块稳定性校验 `empty_form_checks`、`stream\r`→`\n` 与孤立间隙空格涂白；`OutlineBuilder` 支持 `ObjectId` 与带代号 `PdfRef`）。
  - `core/kdh.py`：`KdhPdfSource`（32 字节签名与 `0x28` 版本 `[0,0,2,0]|[1,0,0,0]` 校验、偏移 `254` 起 6 字节循环异或 `FZHMEI` 按块解码、160 字节历史窗口 `startxref`/`%%EOF` 定位与多尾歧义拒绝）与 `convert_kdh`（`PdfContext` 偏移 `+254` 映射）。
  - `core/inspect.py`、`core/convert.py`、`cli.py`：`CONVERTIBLE_FORMATS` 扩展至 `{PDF, KDH, HN, C8}`，`inspect` 补齐 PDF/KDH 的 `page_count` 与 `has_outline`（新增 `index_pdf`），`convert` 新增 `convert_with_ttkn_response`，CLI 新增 `--ttkn-response-file FILE`（拒绝 `-`、空路径与重复指定，保留输入与响应文件句柄至提交后，同文件与悬空符号链接失败关闭保护，`fsync` 后原子替换再输出警告）。
- 验收与复核结果：
  - **2 份纯净参考 PDF 夹具**（`valid_nested_outline.pdf`、`valid_out_of_order_objects.pdf`）逐字节原样复制一致。
  - **5 份损坏参考 PDF 夹具**（`invalid_stream_length.pdf`、`invalid_xref_offset.pdf`、`invalid_page_count.pdf`、`duplicate_object.pdf`、`truncated_xref.pdf`）经 API 与 CLI 均返回带字节偏移的 `MalformedError`（`PDF at byte ...`），零字节输出且无目标文件或 `.caj2pdf.tmp` 残留。
  - **2 份真实 PDF 样本**（`issue-33/test2.caj` 26 页、`issue-33/test3.caj` 11 页）与 **3 份真实 KDH 样本**（`issue-21` 6 页、`issue-34` 67 页、`issue-48` 1 页）`inspect` 页数/目录状态与 `matrix.json` 全一致，转换结果经 `pypdf`、`pypdfium2` 及 `PdfIndex.open` 复索引全部通过（零残留修复项）；至此 56 份样本中已有 **32 份**（27 HN/C8 + 2 PDF + 3 KDH）完成页数核验并可入队等待转换（其余 24 份为 17 CAJ + 7 TEB）。
  - **TTKN 加密 PDF 夹具**（`authored.pdf`）经 API 与 CLI `--ttkn-response-file` 均解密出精确明文内容流（含 1/7/31/257 字节分块与 3 字节短读逐字节一致）；错误与大写响应串报 `EncryptedError` 且错误输出不含任何凭据文本；响应文件受防覆盖保护。
  - 目视抽检渲染首页：`issue-21`、`issue-34`、`issue-48`（KDH）与 `issue-33/test2.caj`（PDF）中英文排版、色彩、竖排与双栏均清晰无误。
  - 独立 Rust 对照复核（`Stage 5 Parity Reviewer`）确认核心解析/尾部/对象流/`resource_repair`/`empty_form`/KDH/TTKN 密码算法一致，并修复所报 1 项高优先级（CLI 覆盖保护、悬空符号链接、提交前同句柄复检与 `fsync`）、5 项中优先级（`--ttkn-response-file` 重复与错误序、`OutlineBuilder` 顺序预留、`ttkn/wrapper.py` XML 声明属性序/属性 `&`/错误类型与 `<!DOCTYPE` 边界、减少秘密 `bytes` 复制、精确 64 位 `size_of` 常量）及低优先级项（`swap_remove`、取消优先级、`convert` 校验顺序、`_Output` 毒化、先计数后分配、过长数字守卫与 docstring）。
  - 最终验证：`ruff check .` 全通过、`mypy`（73 个源文件）0 问题；完整快速测试先跑出 **799 / 800 通过**（31 个 `@pytest.mark.full` 跳过，49.38s，仅新增 `<!DOCTYPE unclosed<right-meta>` 回归用例报错），修复 `ttkn/wrapper.py` 的 `_has_closed_doctype` 后复跑 `ruff`、`mypy` 及 `test_ttkn.py` + `test_stage5_pdf_kdh.py`（**10 / 10 通过**，1.37s）。

## 阶段 6：CAJ（`CAJ\0`）容器解析、PDF 片段重建与损坏修复

状态：已完成（2026-12-06）。

- 新增与更新模块：
  - `core/bookmarks.py`、`core/hnc8/outline.py`：将 `Bookmark`、`BookmarkVisitor`、`MapPage` 与 `decode_gb18030` 提升至 `core/bookmarks.py`（`hnc8/outline.py` 原样重导出），彻底消除跨包循环导入。
  - `core/caj/`：
    - `metadata.py`：严格 `CAJ\0` 头、512 行批量页表（12 字节/行，允许零长度行，严格连续性与正唯一页对象号校验）与 308 字节 GB18030 目录读取器（`CajPageRow`、`CajMetadata`、`parse_metadata`，`CajContext(record)` 1-based 定位与精确 64 位 `size_of` 上限）。
    - `converter.py`：`convert_caj`、`CajConvertSummary`、`ExtendedSource`（先全片段扫描，畸形 PDF 时按倒序页表行收集候选并重试，必要时执行 `SubstitutionPlan` 稀疏视图重扫与前后 SHA-256 校验，合成缺失 `/Pages` 分组与根节点的 CAJViewer Letter `[0 0 612 792]` 兜底 `/MediaBox`，校验 QITE `source_paths`、修复悬空直接/间接 `/Dest` 与缺失可选 `/AP` 链接，支持 `--allow-damaged` 空白页替换）。
  - `core/pdf/fragment.py`、`core/pdf/outline.py`、`core/pdf/xref.py`、`core/pdf/types.py`：
    - `fragment.py`：`FragmentObject`、`FragmentPlan`、`InspectedObject`、`InspectedPlan`、`append_replacement`、`reconstruct_fragment_with_bookmarks`、`reconstruct_inspected`（支持跨块涂白重复相同 `/MediaBox`、保留 `/PageLabels`、`/XYZ null null null` 书签写出、复用 `PageWalk` 校验已有页树）。
    - `outline.py`：新增 `OutlineItem`、`write_item`、`write_root`。
    - `xref.py`：`write_xref(..., dense=True)` 改为 **O(1) 内存前向流式写出**（每 200 行刷写一次，彻底消除稀疏高编号片段构造反向 `free_next` 字典导致的内存放大）。
    - `types.py`：新增 `OmittedPage(page_index, offset)`。
  - `core/pdf/input/`（9 个 CAJ 片段检查、扫描与修复子模块）：
    - `fragment_inspect.py`（`FragmentKind`、`FragmentInspection`、`inspect_head`、`PlannedObject`、`parse_planned_object`、`finish_planned_object`、`inspect_generated_object`）
    - `fragment_scan.py`（`collect_fragment_candidates`、`scan_fragment_with_candidates`、`scan_damaged_fragment`、最多 16 轮间接 `/Length` 批量重试与重放去重）
    - `recovery.py`（`try_recover`、`PatchedSource`、`blank_fragment_page`、`substitute_damaged_pages`、`find_endstream`）
    - `orphan.py`、`epilogue.py`、`empty_form.py`（补齐 `candidate`）、`catalog_recovery.py`、`pattern_matrix.py`、`source_path.py`、`stream_substitution.py`（`0xCA 0xA7 0xC2 0xE4 -> 0xB5 0xF4` 校验和 + SHA-256 + 页表锚点三重验证）、`link_repair.py`。
  - `core/inspect.py`、`core/convert.py`、`cli.py`、`__init__.py`：`CONVERTIBLE_FORMATS` 扩展至 `{PDF, CAJ, KDH, HN, C8}`（仅剩 `NH`/`TEB`/`CAA` 暂不支持）；`inspect` 补齐 CAJ 页数与书签（新增 `read_outline`）；`convert` 新增 `allow_damaged` 与 `omitted_pages`；CLI 新增可重复 `--allow-damaged`、`EXIT_PARTIAL = 3` 及逐页标准错误告警。
- 验收与复核结果（对照 `caj2pdf-rust` v0.8.1 `@ 5d5b3e4`）：
  - **17 份真实 CAJ 样本全量验收**（总耗时约 7.54s，按 SHA-256 定位）：
    - **16 / 17 严格模式无损转换通过**（含 v0.7.0 新增恢复的 `issue-20`、`issue-25`、`issue-85`、`issue-90`，高于 `HANDOVER.md` 所引旧版 v0.4.0 的 12/5 基线），`pypdf`、`pypdfium2` 与 `PdfIndex.open` 复索引全部通过（0 项待修复）；其中 `issue-77`（75 页、58 书签）全部 58 条书签的层级、标题与目标页码逐条核对一致，`issue-25` 保留 `/PageLabels`，`issue-20` 全部 63 页 Flate 流正常解压。
    - **1 / 17 严格模式拒绝**：`issue-39`（`5e1ea482a56a...`）在精确字节偏移 **`898312`** 返回 `MalformedError`（写入 0 字节，CLI 退出码 `1`，无目标文件或 `.caj2pdf.tmp` 残留）；开启 `--allow-damaged` 后 CLI 返回退出码 **`3`**、输出 4 条逐页告警，并生成可读的 80 页 / 72 书签 PDF，精确替换 4 页空白页（1-based：`24, 25, 27, 31`）。
  - **全 56 份矩阵样本 `inspect` 与批处理队列补验完成**：49 份受支持样本（27 HN/C8 + 17 CAJ + 3 KDH + 2 PDF）页数全部与 `matrix.json` 一致并正常入队（`waiting=49`），仅 7 份 TEB 样本标记为 `暂不支持`（`unsupported=7`）。
  - 目视抽检渲染：`issue-77`（612×792 Letter 兜底）、`issue-20`、`issue-25`、`issue-90` 首页文字、纹理与彩色封面均清晰完整，`issue-39` 第 24 页为空白 A4（596×842，0 非白像素）。
  - 独立 Rust 对照复核（`Stage 6 CAJ Parity Reviewer`）确认 14 个文件对零差异，并修复所报 1 项高优先级（`xref.py` 稀疏密集 xref 改为 O(1) 内存流式写出）、2 项中优先级（`stream_substitution._inflate` 多步尾字节不重复扣除 `unconsumed_tail`、`fragment._build_outline_nodes` 拒绝负 `depth`）及低优先级项（`fragment_scan._index_object` 重复键上限顺序、`fragment.py` 64 位 `size_of` 常量与空 `kid_buf` 写入、`metadata.py` 每次重新读取 `source.size()`、`cli.py` 逐行忽略告警写错、`empty_form.__all__` 与 docstring），补齐 3 个回归测试。
  - 最终验证：`ruff check .` 全通过、`mypy`（87 个源文件）0 问题、完整快速测试 **`839 passed, 31 deselected`（62.03s）**。

## 阶段 7：C8 / HN-B 原生文字页、OpenType 字体嵌入与 C8 URI 链接

状态：已完成（2026-12-06，已通过用户检查点，提交 `b531a89`）。

- 已解决的遗留事项（对应 `HANDOVER.md` §8）：
  - 彻底移除 `core/hnc8/structure.py` 中约 320 行阶段 1 临时原生文本框架解析代码，`inspect_text` 直接复用正式模块 `core/hnc8/native.py`。
- 新增与更新模块（**零内嵌字体字节、零内嵌样例文件**）：
  - `core/pdf/font/`（7 个纯 Python 标准库模块，无需 `fontTools` 参与运行时子集化）：
    - `tables.py`：8 张 OpenType 元数据表（`head`、`hhea`、`maxp`、`cmap` 0/4/6/10/12/13、`hmtx`、`OS/2`、`post`、`name`）按需解析，对齐 `xberg-ttf-parser` 1.1.0。
    - `encoding.py`：`GlyphCharacters`、`CharacterMap`（精确模拟 Rust 2 的幂扩容分配计数 `8/2` 字节）。
    - `bands.py`：`detect_horizontal_bands` / `rectangles`（检测 `1..=8` 条无提示全 em 不相交水平矩形装饰线轮廓）。
    - `subset.py`：TrueType 子集化（复合字形闭包重映射、4 字节对齐、快速 `Measure` 校验和、`0xB1B0AFBA` 全局校验、确定性 6 字母 SHA-256 `TAG+name`）。
    - `full.py`：完整 TrueType 嵌入（单字体原样复制与 TTC 选面重打包并剔除 `DSIG`、两遍 `same_overlap` + SHA-256 TOCTOU 防篡改）。
    - `cff.py`：CID-keyed CFF1 子集化与 Type 2 charstring 去子程序化（`MAX_SUBR_DEPTH=10`、`MAX_STACK=48`、`MAX_CHARSTRING_BYTES=256 KiB`）。
    - `__init__.py`：`OpenTypeFont`、`FontEmbedding`、`FontGlyph`、`OS/2.fsType` 嵌入权限与 PostScript 名称校验。
  - `core/pdf/`（`document_text.py`、`document_links.py`、`document.py`、`__init__.py`）：
    - `Type0`/`CIDFontType2`/`CIDFontType0`、`FontFile2`/`FontFile3`、`CIDToGIDMap`、共享 `/CajUnicode`（排除代理区 `D800–DFFF`）与每字体 `/CajMappedUnicode`（支持辅助平面 UTF-16BE）、256-CID `/W` 宽度数组、`FontDescriptor`。
    - `ContentPageWriter`（普通/映射/替换/别名/装饰 `/Artifact BMC` 字形、`substituted_glyphs` 计数、内联图像、`bilevel_overlay` `/ExtGState /BM /Multiply`、线段、折线描边与多边形填充）。
    - `LinkAnnotation` 与 `write_link_annotations`（`MAX_LINKS=8192`、`MAX_URI_BYTES=4096`、Form XObject `/AP /N` 显式填充虚点线、`ASCII` 大写十六进制 `/URI <...>`）。
  - `core/hnc8/`（`native.py`、`native_glyphs.py`、`appinfo.py`、`appinfo_links.py`、`placement.py`、`native_page.py`、`compose_native.py`、`structure.py`、`__init__.py`）与 `core/bookmarks.py`（`decode_gb18030_two_byte`，23,940 个双字节码位与 Rust 零差异）：
    - 完整原生记录分帧与模式 0/2 字符/图像坐标解码、字形别名校验与二分查找、C8 附加信息全 XML 预扫描与 URI 链接解析（传播 `Cancelled`/`UnsupportedFormat`，其余缺陷降级为 `IGNORED`）。
    - C8 模式 2 与 HN-B 模式 0/2 经验排版几何与页面写出（含 `0xA661`/`U+E6C7 -> U+0403` `ActualText` 视觉替代、`8090` 根号折线、`8006–8008` 127 灰细线、`8010` 水平条带拉伸与平铺花边、内联图像 Type-0/1/2/3 与 HN-B 仅允许 Type-2/Type-3 守卫、C8 `/Info` `CNKI_DOI`/`CNKI_URL`）。
    - 纯图像型 HN/C8 文档即使传入外部字体也走原图像路由，输出逐字节一致。
  - `core/bundled_fonts.py` & `core/convert.py`：仅移植参考项目已测量的预设元数据/校验和/别名表（`MODE0` 12 条、`MODE2` 441 条、`SYMBOLS` 21 条、`ORNAMENTS` 4 条、`PACK_SIZE=61,493,200` 与 `PACK_SHA256`）；严格 `configure_bundled_fonts` 保留 `FULL` 默认值，新增 `configure_cajviewer_fonts` 严格按大小校验 10 个 `HG*_CNKI` 角色并允许本机补丁版 Windows `simsun.ttc` 担任角色 10（无别名/符号/装饰项绑定）。
  - `fonts.py`、`cli.py`、`batch/engine.py`、`batch/models.py`、`__init__.py`：
    - 支持 `--fonts`/`--font-dir`（支持 `caj2pdf-fonts-v1.bin` 外置包、CAJViewer `Resource/cajfonts` 目录或 `cjk.*`/`latin.*` 角色目录）、全部 11 个 `--font-<role> FILE[#N]`、`--font-embedding <subset|full>`（目录/CLI/批处理默认 `subset`，约 300 KB/篇；传 `full` 可逐字形完整嵌入）、`--font-glyph`、`--decoration-char`/`--decoration-glyph`/`--decoration-font-identity`、`--symbol-glyph`/`--symbol-font-identity`、`--no-system-fonts` 与 `CAJ2PDF_FONT_DIRS` 环境变量自动探测。
    - `detect_default_font_dir()` 校验全部 10 个 `HG*_CNKI` 文件；打开的字体句柄全程受 `os.path.samestat` 防覆盖保护（含 `--force`）；`substituted_glyphs > 0` 时输出与参考项目逐字一致的标准错误警告并保持退出码 `0`；批处理 `default_converter` 自动接入 `settings.font_dir`。
- 验收与复核结果（对照 `caj2pdf-rust` v0.8.1 `@ 5d5b3e4`）：
  - 本机实测全部 **6 份延后原生文字样本（3 份 C8 + 3 份 HN-B，共 29 页）+ 2 份图像型 C8 样本**（`tests/acceptance/test_stage7_native_text.py -m full`，`8 passed in 15.75s`），`PdfIndex.open` 复索引均为 0 修复项，`pypdf` 与 `pypdfium2` 文字提取、页数、字形数、内联图像数、URI 链接数全部精确一致：
    - `issue-100`（`3f3b9b57d692`，HN-B 12B 模式 2）：4 页，5,969 字形，0 链接，329,103 B
    - `issue-63`（`63870d12f206`，HN-B 20B 模式 0）：4 页，7,929 字形，0 链接，319,097 B
    - `issue-65`（`e1b17805a87f`，HN-B 20B 模式 2）：6 页，8,084 字形，2 JPEG，0 链接，1,196,014 B
    - `issue-66`（`90e7b47716c3`，C8 20B 模式 2）：6 页，6,638 字形（+ 第 6 页 45 枚 `>>>` 平铺花边），2 Type-0 + 1 Type-3 JBIG2，23 条 URI 链接 `[13,1,1,1,0,7]`，`CNKI_DOI`/`CNKI_URL` 完整，子集 299,874 B；`FULL` 模式独立冒烟产出 **21,821,382 B**（对照 Rust 参考 **21,821,487 B**，仅 105 B zlib 后端差异）
    - `issue-90/4-[21]`（`1b9aa912e0bc`，C8 20B 模式 2）：4 页，6,579 字形，7 Type-0 + 1 JPEG，0 链接，445,356 B
    - `issue-90/4-[24]`（`03770ea1cdeb`，C8 20B 模式 2）：5 页，7,721 字形，9 Type-0 + 2 JPEG，0 链接，738,059 B
    - `issue-33`（`35951c377579`，2,763,182 B）与 `issue-58`（`8974d024e0cb`，368,019 B）：带字体/CLI `--fonts` 转换结果与无字体转换**逐字节一致**。
  - 至此 56 份矩阵样本中 **全部 49 份受支持格式样本（19 HN-A + 3 HN-B + 5 C8 + 17 CAJ + 3 KDH + 2 PDF）** 均已打通转换（仅 `issue-39` 需 `--allow-damaged` 替换 4 页损坏页，其余 7 份为 `TEB`）。
  - 目视抽检 9 张 120 DPI 渲染图（`issue-100` p1、`issue-63` p1、`issue-65` p1、`issue-66` p1/p3/p6、`issue-90/4-[21]` p1/p2、`issue-90/4-[24]` p1）：宋/黑/楷/拉丁字体、数学根号与希腊字母、内联 JBIG1/JBIG2 图表、虚点线 URI 链接下划线与 `>>>` 平铺花边均清晰无乱码。
  - 独立只读对照复核（`Stage 7 Native Text Parity Reviewer`）：0 项 Critical，AST 与非文本扫描确认零嵌入字体/样例；修复所报全部 **3 项 High**（HN-B 拒绝 Type-0/Type-1 图像记录、`--fonts` 预设遇纯图像 HN/C8 保持逐字节一致且遇非 HN/C8 返回退出码 1、不完整 CAJViewer 目录自动探测不误报退出码 2）、**Medium**（`tables.py` 与 `xberg-ttf-parser` 10 项细节、`FILE#N` 字面文件名优先、CLI 重复/前置/退出码/解析规则与 `CAJ2PDF_FONT_DIRS` 支持；`SUBSET` 作为 CLI/目录默认嵌入模式保留为有意识的体积优化，显式 `--font-embedding full` 对齐 Rust `FULL`）及主要 **Low**（IEEE-754 远离零半入、`BaseException` 句柄释放、拒绝孤立代理码点、重复 `symbol_glyphs` 取首项、`italicAngle` `f32` 格式、`_SIZE_OF_FONT_OBJECT = 56`、`-o .` 防 `ValueError` 与过时文档字符串），补齐回归单测。
  - 最终验证（全部在最后一次代码修改后执行）：`ruff check .` 全通过、`mypy`（103 个源文件）0 问题、完整快速测试 **`873 passed, 39 deselected`（77.07s）**、Stage 7 真实样本验收 **`8 passed`（15.75s）**。

## 阶段 8：Windows 独立打包、浏览器下载完善与收尾

状态：已完成（2026-12-06，全 0–8 阶段全部收官）。

- 浏览器下载与界面完善：
  - `ui/delivery.py` 与 `ui/app.py`：新增带局域网口令会话鉴权与 `outputs_dir` 越界防护的 HTTP 下载端点 `/api/download/{job_id}`（RFC 5987 UTF-8 `Content-Disposition` 完整支持中文文件名、`Cache-Control: no-store`、`X-Content-Type-Options: nosniff`）与 `/api/download-all`（`ZIP_STORED` 批量打包、自动重名消歧、`BackgroundTask` 响应结束后自动删除 `.caj2pdf.zip.tmp`）；浏览器模式任务列表已完成行增加快捷下载图标，左侧边栏增加「打包下载全部 PDF (.zip)」按钮；更新设置弹窗过时文案并联动 `CAJ2PDF_FONT_DIRS` 自动检测。
  - 修复 FastAPI 在 `from __future__ import annotations` 下的延迟注解解析问题；新增 `tests/unit/test_web_delivery.py`（5 项单测）。
- 依赖瘦身与冻结运行适配：
  - 从 `pyproject.toml` 移除运行时未使用的 `fonttools` 依赖；新增 `[dependency-groups] packaging`（`pyinstaller>=6.11.0`，实装 `6.22.3`）。
  - `batch/models.py`：`default_data_dir()` 支持便携模式标记文件 `portable.flag`（冻结程序同目录存在该文件时将数据存入 `.\data`，仍允许 `CAJ2PDF_DATA_DIR` 覆盖）。
  - `core/_jbig1_kernel.py` 与 `core/jbig2/_jbig2_kernel.py`：冻结态自动关闭磁盘缓存（`_CACHE = not getattr(sys, "frozen", False)`），避免 PyInstaller 下 `no locator available` 异常且绝不向只读安装目录写入 `.nbc`/`.nbi` 残留。
- Windows 打包工具链（`packaging/`）与用户文档：
  - `packaging/entry_cli.py`（控制台 CLI）与 `packaging/entry_gui.py`（无黑框窗口 GUI，含 `sys.stdout`/`sys.stderr` 空流防护与 `multiprocessing.freeze_support()`）。
  - `packaging/generate_icon.py` 与 `packaging/caj2pdf.ico`（纯 Python 标准库生成 16/32/48/256 px 图标，无外部版权素材）。
  - `packaging/caj2pdf.spec`：双 EXE（`caj2pdf-py.exe` CUI + `caj2pdf-gui.exe` GUI）共享同一 `PYZ` 与 `_internal/` 目录，打包 NiceGUI 静态资源、`pywebview`/`pythonnet`/`clr_loader` WebView2 桥接库、`llvmlite` 与包元数据，排除 dev/测试依赖。
  - `packaging/caj2pdf.iss`：Inno Setup 6 脚本（默认每用户 `%LOCALAPPDATA%\Programs\caj2pdf-py` 无需提权，支持可选桌面快捷方式与用户 `PATH` 注册/干净移除，卸载时交互询问或经 `/PURGEDATA` 清理 `%LOCALAPPDATA%\caj2pdf-py`）。
  - `packaging/build_windows.ps1`：一键构建便携 zip、安装包 exe 与 `dist/SHA256SUMS.txt`，内置零 `.ttf`/`.otf`/`.ttc`/样例文件门禁校验（`dist/` 与 `build/` 已在 `.gitignore` 中忽略）。
  - `docs/USER_GUIDE.md`：简明中文用户手册（格式支持表、安装/便携/卸载、三种用法、外部字体配置、退出码与常见排查）。
- 构建产物（均经零字体/样例门禁校验，位于本地 `dist/`，未提交入 Git）：
  - `caj2pdf-py-0.1.0-win64-portable.zip`：**108.81 MB**（SHA-256 `d2f7c24a590bf66b3ffe06221b7f8a0514d5bc974be298ad1affbc3923fd8f64`）
  - `caj2pdf-py-0.1.0-win64-setup.exe`：**88.29 MB**（SHA-256 `3a1a832c851d3358f3e9beab7e7fe8c5824661ee1e0d6a7fcceb626885e61785`）
- 发布前收尾增强（`v0.1.0`）：
  - **核心测试覆盖率核验**（`coverage run --source=src/caj2pdf_py/core -m pytest -q`）：全部 `core/` **86%**（21,356 语句 / 3,046 未覆盖），排除 Numba `@njit` 内核 **87%**（21,119 语句 / 2,848 未覆盖），达到 `HANDOVER.md` ≥ 85% 要求（另 `native_page.py`/`compose_native.py` 其余分支由 `@pytest.mark.full` 真实样本验收覆盖）。
  - **GUI / 批处理补齐 `allow_damaged` 与告警日志**：`BatchSettings` 新增 `allow_damaged: bool = False`（SQLite 键值持久化，兼容旧库），`ui/app.py` 设置弹窗与侧边栏同步展示，`default_converter` 返回 `ConversionReport` 并将私用区视觉替代字形与损坏空白替代页码记入 `job.warnings` 及 `WARN` 日志。
  - **自动化工作流与仓库卫生**：新增 `.github/workflows/ci.yml`（Windows/Ubuntu 零字体门禁 + `ruff` + `mypy` + `pytest -q`）、`.github/workflows/release.yml`（`v*` tag 自动构建 Windows 安装包/便携包并发布 Release）与 `CHANGELOG.md`；脱敏 `HANDOVER.md` 第 38 行旧临时目录用户名路径，清理 `.coverage` 与 `%TEMP%\caj2pdf-smoke`。
- 端到端验收结果：
  - 首轮 20 份全量验收（耗时 87.4 秒，剥离 Python/`uv`/`.venv` 环境）：静默安装 `setup.exe` → 验证 `caj2pdf-py.exe`（CUI=3）与 `caj2pdf-gui.exe`（GUI=2）、开始菜单组与 `HKCU\...\Uninstall` 注册表项、零字体/样例夹带；转换 **20 / 20 份真实样本（共 594 页）**：6 份原生文字（3 HN-B + 3 C8，含 `issue-66` 23 条 URI 链接与 `pypdfium2` 可选中文文字）、2 份图像 C8（JBIG1 + JBIG2）、2 份 HN-A（`issue-47` 37p + `issue-29` 48p）、3 份 KDH、2 份 PDF、5 份 CAJ（4 份严格模式含 `issue-77`/`issue-20`/`issue-25`/`issue-2` + `issue-39` 严格拒绝退出码 `1` 及 `--allow-damaged` 退出码 `3` 输出 80 页），另验证 1 份 TEB（`issue-61/1.teb`）明确拒绝退出码 `1` 且零残留；实测 `web` 中文文件名下载、ZIP 批量打包与 `--password` `401` 拦截、便携 zip `.\data\queue.db` 与静默卸载零残留。
  - 最终 `v0.1.0` 重打包复验（耗时 27 秒）：确认 `portable.zip` 与 `setup.exe` 包含最新 `README.md`/`USER_GUIDE.md` 且零字体/样例；静默安装后在隔离环境复验 `issue-66`（299,874 B）、`issue-58`（368,019 B）、`issue-39 --allow-damaged`（退出码 `3`，2,371,394 B）；**真实启动 `caj2pdf-gui.exe`** 确认无崩溃存活并初始化 `queue.db`（安装目录内零 `EBWebView` 残留）；静默卸载后安装目录、开始菜单与卸载注册表项全部零残留（因本机已有阶段 2 遗留的 `%LOCALAPPDATA%\caj2pdf-py`，未传 `/PURGEDATA`）。（说明：尚未在另一台完全未装 Python 的纯净 Windows 虚拟机上复测。）
  - 最终代码检查（全部在最后一次代码修改后执行）：`ruff check .` 全通过、`mypy`（103 个源文件）0 问题、完整快速测试 **`879 passed, 39 deselected`（81.57s）**。

## 留到后续阶段处理的事项

详细的说明见 `HANDOVER.md` 第 8 节。

- 如需公开发布，建议另找一台完全未安装 Python 的纯净 Windows 10/11 机器（或 Windows Sandbox）实测双击安装、桌面窗口 WebView2 渲染与带 `/PURGEDATA` 卸载流程；并确认是否保留 `pyproject.toml` 中的作者信息（`Boris007 <450118331@qq.com>`）。
- 跨平台通用系统字体 PostScript 名扫描（`caj2pdf-rust` `system_fonts.rs`，用于在未安装 CAJViewer 时扫描系统 `SimSun`/`Times New Roman` 等回退字体）暂未移植；当前支持 Windows `TTKN\CAJViewer*\Resource\cajfonts` 自动探测、`CAJ2PDF_FONT_DIRS` 环境变量以及显式 `--fonts`/`--font-<role>` 参数。
- 压缩数据损坏时，报错的位置和具体原因可能与参考项目不同（使用了不同的解码库）。
- `NH`、`TEB`、`CAA` 三种格式目前仅识别并报告“暂不支持”，与参考项目 `caj2pdf-rust` v0.8.1 一致。

## 后续状态

阶段 0 至阶段 8 已全部完成，项目达到首个完整可分发版本（`0.1.0`）。

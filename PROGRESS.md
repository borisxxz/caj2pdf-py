# 进度记录

本文件记录 caj2pdf-py 的实施进度。完整的交接说明（背景、约定、遗留事项、后续计划）见 `HANDOVER.md`。

## 本机配置

- 虚拟环境 `.venv`（Python 3.11），用 uv 管理；软件包来源为清华镜像，配置在 `pyproject.toml` 中。
- 参考项目是开源的 caj2pdf-rust（v0.8.1），本机路径写在 `local_paths.json` 里。这个文件已被 Git 忽略。
- 真实样本是一个公开的样例收集仓库在本机的副本，已固定在 `D:\tem\2\caj2pdf-samples`，路径写在 `local_paths.json` 里。
- 也可以用环境变量 `CAJ2PDF_RUST_REPO`、`CAJ2PDF_SAMPLES_DIR` 覆盖这两个路径。

## 常用命令

```text
uv run python -m caj2pdf_py convert INPUT -o OUTPUT [--no-bookmarks] [--allow-damaged] [--ttkn-response-file FILE] [-f|--force]  转换文档为 PDF
uv run python -m caj2pdf_py gui                                    启动桌面窗口界面（pywebview + NiceGUI）
uv run python -m caj2pdf_py web [--port 8765] [--password 口令]    启动浏览器界面服务
uv run python -m caj2pdf_py inspect 文件路径 [--json] [--bookmarks] [--pages]   检查一个文档
uv run pytest -q                                  快速测试（约 60 秒）
uv run pytest -m full -q tests/acceptance/test_stage3_convert.py  21 份 HN-A/C8 图像样本完整转换验收（约 8 分钟；单跑 4 份 JBIG2 约 3 分钟）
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

## 留到后续阶段处理的事项

详细的说明见 `HANDOVER.md` 第 8 节。

- `core/hnc8/structure.py` 中仍保留原生文本记录（`native.rs`）的临时框架解析代码，待阶段 7 建立正式原生文本模块后替换。
- C8 / HN-B 原生文字页与 C8 URI 链接尚未实现（阶段 7，影响 6 份 HN/C8 样本；本机已检测到 `CAJViewer9.0/Resource/cajfonts` 全部 9 个 `HG*_CNKI` 字体与 Windows 系统字体）。
- 压缩数据损坏时，报错的位置和具体原因可能与参考项目不同（使用了不同的解码库）。
- `pyproject.toml` 的作者字段保留现有配置（`Boris007 <450118331@qq.com>`）。

## 下一步

1. **阶段 7**：C8 / HN-B 原生文字页与 C8 URI 链接（接入外部 CAJViewer / Windows 字体）。
2. **阶段 8**：Windows 打包（安装程序与便携 zip）及 20 份样本端到端安装/卸载验证。

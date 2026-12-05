# 进度记录

本文件记录 caj2pdf-py 的实施进度。完整的交接说明（背景、约定、遗留事项、后续计划）见 `HANDOVER.md`。

## 本机配置

- 虚拟环境 `.venv`（Python 3.11），用 uv 管理；软件包来源为清华镜像，配置在 `pyproject.toml` 中。
- 参考项目是开源的 caj2pdf-rust（v0.8.1），本机路径写在 `local_paths.json` 里。这个文件已被 Git 忽略。
- 真实样本是一个公开的样例收集仓库在本机的副本，路径同样写在 `local_paths.json` 里。它目前在临时目录中，建议移到固定位置。
- 也可以用环境变量 `CAJ2PDF_RUST_REPO`、`CAJ2PDF_SAMPLES_DIR` 覆盖这两个路径。

## 常用命令

```text
uv run python -m caj2pdf_py inspect 文件路径 [--json] [--bookmarks] [--pages]   检查一个文档
uv run pytest -q                                  快速测试（约 40 秒）
uv run pytest -m full -q tests/acceptance/test_jbig1_oracle.py    1,400 张黑白图像的完整验收（约 30 秒）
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

## 留到后续阶段处理的事项

详细的说明见 `HANDOVER.md` 第 8 节。

- 用 numba 解码时，解码过程中不检查取消请求；解码结果整体保存在内存里。阶段 3 实现按行输出的解码器时解决。
- `core/hnc8/structure.py` 中有文字记录、压缩数据和原生记录解析的临时移植代码，阶段 3、7 应建立正式模块并替换。
- PDF、CAJ、KDH 还没有读取代码：`inspect` 对它们只报告格式，页数和目录为未知；当前版本不能转换任何格式。
  `core/inspect.py` 中的 `CONVERTIBLE_FORMATS` 列出了当前版本能转换的格式，每实现一种就加入。
- 压缩数据损坏时，报错的位置和具体原因可能与参考项目不同（使用了不同的解码库）。
- `pyproject.toml` 的作者字段由 uv 根据本机的 Git 配置自动填入。如果以后要公开发布，需要有意识地决定是否保留。

## 下一步

阶段 2：界面和批处理第一版。任务、验收标准和界面布局见 `HANDOVER.md` 第 9 节。

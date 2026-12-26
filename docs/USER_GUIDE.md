# caj2pdf-py 使用说明

`caj2pdf-py` 是一款纯本地运行的开源工具，用于将知网下载的 `CAJ`、`HN`（HN-A / HN-B）、`KDH`、`C8` 及 `PDF` 文档转换为标准 PDF，支持桌面窗口、浏览器（含局域网）与命令行三种使用方式。

> **免责与分发声明**：本程序按 MIT 许可开源，转换规则参照 `caj2pdf-rust`（v0.8.1）实现。本程序**不附带任何字体文件，也不附带任何样例文档**，全程离线本地处理，不向任何外部服务器上传文档或凭据。

---

## 一、支持格式一览

| 格式 | 支持状态 | 说明 |
| :--- | :--- | :--- |
| **CAJ**（`CAJ\0`） | 支持 | 保留目录书签与 `/PageLabels`；自动执行无损损坏修复；严重损坏页可用 `--allow-damaged` 以空白页替代 |
| **PDF** | 支持 | 完好文件逐字节原样复制；自动剥离知网尾部元数据与修复常见结构缺陷；支持提供响应串解密 TTKN 加密 PDF |
| **KDH** | 支持 | 流式解封装并执行完整 PDF 校验与修复 |
| **HN-A**（图像页） | 支持 | 支持黑白 JBIG1、JPEG 及 JBIG2 图像，完整导入目录书签 |
| **HN-B**（原生文字页） | 支持（需外部字体） | 模式 0 / 2，输出可选中、可复制的矢量文字与内联图像 |
| **C8**（图像页 / 原生文字页） | 支持（文字页需外部字体） | 图像页直接输出；文字页输出可选中文字、内联图像、根号/花边、DOI/URL 元数据及**可点击 URI 链接** |
| **NH / TEB / CAA** | 暂不支持 | 可识别格式并明确标记为“暂不支持”，不会静默跳过或输出损坏文件 |

---

## 二、便携版使用（Windows 64 位）

本程序已内含完整运行环境，**无需在电脑上安装 Python**。桌面窗口模式依赖 Windows 内置的 Microsoft Edge WebView2 运行时（Windows 11 已自带，Windows 10 通常已随系统更新自带）。

### 1. 下载与校验

前往 [CNB 最新版本列表](https://cnb.cool/boris007/caj2pdf-py/-/releases)，或直接下载 [v0.1.1 便携版](https://cnb.cool/boris007/caj2pdf-py/-/releases/download/v0.1.1/caj2pdf-py-0.1.1-win64-portable.zip)。

在下载目录打开 PowerShell，执行：

```powershell
Get-FileHash .\caj2pdf-py-0.1.1-win64-portable.zip -Algorithm SHA256
```

比较输出的 `Hash` 与 CNB 发布说明中的 SHA256。也可从 [GitHub 发布页](https://github.com/borisxxz/caj2pdf-py/releases/tag/v0.1.1) 下载同一份便携包和 `SHA256SUMS.txt`，核对便携包对应的那一行。程序未使用商业代码签名；若 SmartScreen 提示“未知发布者”，请先完成校验，再决定是否选择“更多信息 → 仍要运行”。

> **v0.1.0 安装版用户请先备份。** 原版卸载程序会清理安装文件夹。若曾将论文、输出文件或其他个人文件放在其中，请先移到安装目录之外，再卸载或升级。便携版不使用卸载程序。v0.1.1 安装版改为只卸载程序文件，升级时旧版独有文件可能留在目录内。

### 2. 免安装便携版

1. 解压 `caj2pdf-py-<版本>-win64-portable.zip` 到任意可写目录（如 `D:\Tools\caj2pdf-py`）。
2. 目录内自带 `portable.flag` 标记文件：所有队列数据库、设置、上传与网页输出均保存在同级 `.\data` 文件夹内，不写入系统目录。
3. 双击 `caj2pdf-gui.exe` 启动桌面窗口；命令行请使用 `caj2pdf-py.exe`。
4. 不再使用时直接删除整个解压文件夹即可。

---

## 三、三种使用方式

### 方式 1：桌面窗口模式（`caj2pdf-gui.exe`）

若自定义输出目录不可写或被同名文件占用，请在设置中更换目录，再重试失败项。批量转换时，来自不同目录的文献可能生成同名 PDF。希望每个结果都保留时请选择「自动重命名」。不要对需要保留的输出使用「覆盖」。

双击 `caj2pdf-gui.exe` 启动（无黑框控制台窗口）：

1. **添加文档**：点击顶部「添加文件」「添加文件夹」，或使用「路径导入」粘贴本地路径。
2. **自动识别**：入队后后台自动识别格式、容器变体、页数、书签数与结构警告。
3. **开始转换**：点击「开始」并发转换，支持「暂停 / 继续」「取消」「重试失败/取消」；队列状态持久化在本地 SQLite 数据库中，异常关闭后重启会自动恢复并清理残留 `.caj2pdf.tmp` 临时文件。
4. **查看结果**：选中已完成任务后点击右侧「打开」或「所在文件夹」。
5. **设置项**（右上角「设置」）：输出位置（源文件目录或统一目录）、命名规则（支持 `{stem}`、`{format}`、`{date}`）、重名策略（跳过 / 自动重命名 / 覆盖）、保留书签开关、**损坏 CAJ 页用空白页替代开关**（相当于 `--allow-damaged`）、文字页字体目录（支持一键「自动检测」）、并发任务数与浅/深色主题。转换期产生的私用区字形视觉替代或空白页替代告警会自动记入任务详情与日志。

### 方式 2：浏览器与局域网模式（`caj2pdf-py.exe web`）

适合在浏览器中操作，或由一台电脑启动服务供局域网内多台设备访问：

```powershell
# 仅本机访问（默认监听 127.0.0.1:8765 并自动打开浏览器）
.\caj2pdf-py.exe web

# 局域网共享（强烈建议同时设置 --password 访问口令）
.\caj2pdf-py.exe web --host 0.0.0.0 --port 8765 --password 你的口令
```

- **上传**：点击「添加文件 / 添加文件夹」或直接拖拽文件到页面空白区。
- **单文件下载**：任务完成后，点击列表右侧下载图标或详情面板「下载 PDF」按钮（自动保留完整中文文件名）。
- **批量打包下载**：左侧边栏点击「打包下载全部 PDF (.zip)」，将全部已完成 PDF 打包为一个 ZIP（自动处理同名文件消歧，下载完成后服务端自动清理临时 ZIP）。
- **安全与清理**：开启口令后，页面与下载接口（`/api/download/...`、`/api/download-all`）均要求登录后方可访问；可在「设置」中调整单文件上传上限（MB）与服务端文件保留天数。

### 方式 3：命令行模式（`caj2pdf-py.exe`）

```powershell
# 检查文档格式、页数、书签与页面结构（不转换）
.\caj2pdf-py.exe inspect 论文.caj
.\caj2pdf-py.exe inspect 论文.caj --json --bookmarks --pages

# 常规转换（自动探测本机 CAJViewer 字体目录）
.\caj2pdf-py.exe convert 论文.caj -o 论文.pdf

# 显式指定外部字体目录或外置字体包
.\caj2pdf-py.exe convert 原生文字.caj -o 输出.pdf --fonts "C:\Program Files\TTKN\CAJViewer9.0\Resource\cajfonts"

# 完整嵌入 TrueType 字体（默认 subset 子集嵌入约 300 KB；full 约 20 MB）
.\caj2pdf-py.exe convert 原生文字.caj -o 输出.pdf --fonts "字体目录" --font-embedding full

# 遇到无法无损修复的损坏 CAJ 页时，用空白页替代并继续（退出码为 3）
.\caj2pdf-py.exe convert 损坏.caj -o 输出.pdf --allow-damaged

# 解密已测量的 TTKN 加密 PDF（文件内放 32 位区分大小写十六进制响应串）
.\caj2pdf-py.exe convert 加密.caj -o 解密.pdf --ttkn-response-file response.txt

# 覆盖已存在的输出文件（仍禁止覆盖输入文件、响应文件与已打开的字体文件）
.\caj2pdf-py.exe convert 论文.caj -o 论文.pdf --force
```

#### 命令行退出码

| 退出码 | 含义 |
| ---: | :--- |
| `0` | 成功（含 `--help`、`--version`；存在私用区视觉替代字形警告时仍为 `0`） |
| `1` | 读取失败、文件损坏、格式暂不支持或字体加载错误 |
| `2` | 命令行参数错误 |
| `3` | 开启 `--allow-damaged` 后，至少有一页损坏 CAJ 被替换为空白页 |

---

## 四、外部字体配置（仅 C8 / HN-B 原生文字页需要）

图像型文档（CAJ、PDF、KDH、HN-A、图像型 C8）**不需要任何字体**即可直接转换。只有 **C8 与 HN-B 原生文字页**需要外部 OpenType 字体，可通过以下任意一种方式提供：

1. **自动检测本机 CAJViewer（推荐）**：若电脑已安装 CAJViewer 9.0（包含完整 9 个 `HG*_CNKI` 字体文件），程序会自动识别 `...\TTKN\CAJViewer*\Resource\cajfonts` 及 Windows `simsun.ttc`（若需禁用请传 `--no-system-fonts`）。
2. **环境变量 `CAJ2PDF_FONT_DIRS`**：设置为字体目录或外置 `caj2pdf-fonts-v1.bin` 路径（多个路径用 `;` 分隔）。
3. **图形界面设置**：在「设置 → 文字页字体目录」中填写路径，或点击「自动检测」将找到的路径填入设置。留空时，每次转换原生文字页都会依次检查环境变量和本机 CAJViewer。已保存的路径优先，搬迁电脑后如路径失效，请先清空旧值再保存并重试。
4. **自定义角色目录（`--fonts DIR`）**：目录内至少包含 `cjk.ttf`（或 `.otf`/`.ttc`）与 `latin.ttf`，可选 `alternate-latin`、`decoration`、`symbols`、`latin-state3`、`latin-state28`、`latin-state31`、`cjk-sans`、`cjk-kai`、`cjk-system`。也可通过 `--font-cjk FILE[#N]` 等参数逐角色指定（支持 TTC 集合面索引 `#N`）。

---

## 五、常见问题

- **提示“原生文字页需要外部字体目录”**：确认已安装完整 CAJViewer，或在设置 / `--fonts` 中指向包含所需字体的目录。
- **提示 `TEB` / `NH` 暂不支持**：这两种格式目前尚未实现转换，程序会如实报告而不会产生错误 PDF。
- **CAJ 转换报字节偏移损坏错误**：默认严格模式拒绝输出残缺文件；若希望尽量抢救其余正常页面，可在命令行添加 `--allow-damaged`（损坏页将保留原页尺寸替换为空白页，并在标准错误逐页列出页码）。
- **首次转换含黑白/JBIG2 图像页面稍慢 1～2 秒**：这是内置 Numba 加速内核在当前进程内首次即时编译所致，同一批后续页面将以原生速度解码。
- **Windows Defender SmartScreen 弹窗**：本开源软件未购买商业代码签名证书，首次运行可能提示“未知发布者”，请先核对 Release 描述中的 SHA256，再点击「更多信息 → 仍要运行」。
- **数据目录自定义**：设置环境变量 `CAJ2PDF_DATA_DIR` 可覆盖便携版的默认数据保存路径。

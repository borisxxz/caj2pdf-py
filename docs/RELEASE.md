# caj2pdf-py 发布维护指南

每个版本只分发一份 Windows 便携 ZIP。正式发布使用 GitHub Actions 从标签构建的附件，CNB 镜像同一份 ZIP。安装包和校验清单留在 GitHub。可在本地独立打包验收，避免将本机的候选包与正式包混用。

- 仓库：https://cnb.cool/boris007/caj2pdf-py
- Release 列表：https://cnb.cool/boris007/caj2pdf-py/-/releases
- 当前 Release：https://cnb.cool/boris007/caj2pdf-py/-/releases/tag/v0.1.5
- CNB OpenAPI 规范：https://api.cnb.cool/swagger.json

> **重要**：仓库中的 `.github/workflows/release.yml` 是 GitHub Actions 语法，在 cnb.cool 上不会运行。GitHub 发布成功后按第 5–8 节镜像和回读核验。两站同一标签必须指向同一提交。

## 1. 前置条件

- Windows 构建环境。
- 已安装 `uv`、Git、PowerShell 和 `curl`。
- 本文 Bash 示例还需要 `jq`（Git Bash 或 WSL 均可）。
- 发布便携版无需 Inno Setup；只有需要额外生成安装包时才需要 `ISCC.exe`。
- 具备仓库发布权限的 CNB 令牌，权限需包含 `repo-release:rw`。
  - 可复用 Git 凭据中 `host=cnb.cool` 的密码作为 Bearer token。
  - 只在运行时通过 `git credential fill` 读取，**不要**把令牌写入文档、脚本、仓库文件或 shell 历史。

### 构建环境与权限

CI 和 Windows 打包使用 Python 3.11、uv 0.10.8 和 `uv.lock`。CI 同步依赖失败时等 5 秒后按同一锁文件重试一次。镜像仍不可用时检查日志和网络，禁止在检查过程中改写依赖版本。

代码检出不保留 Git 凭据。常规 CI、Windows 构建及手动预检只申请读取仓库的权限。仅推送正式 `v主版本.次版本.修订号` 标签且构建验收成功后，独立的发布任务才申请写权限。它不检出源码，从同一工作流下载已经验收的构建产物，检查传输摘要、两个文件名及其 SHA-256，再将原文件和清单上传到 GitHub。重复发布不会覆盖已有附件。

工作流按提交固定 Action。更新时对照各项目的 `action.yml` 核实 Node 运行时、输入及默认行为，核对发布标签指向的提交，再同时更新工作流和来源。当前使用的官方定义如下。

- [actions/checkout v7.0.1](https://github.com/actions/checkout/blob/3d3c42e5aac5ba805825da76410c181273ba90b1/action.yml)
- [astral-sh/setup-uv v10.4.2](https://github.com/astral-sh/setup-uv/blob/36300bab3f61b84e19f32b6bd26b7897f3c7e951/action.yml)
- [actions/upload-artifact v7.0.2](https://github.com/actions/upload-artifact/blob/cf430e030ddbb5b0abf93d22962f4752f3646cd9/action.yml)
- [actions/download-artifact v8.0.2](https://github.com/actions/download-artifact/blob/9000827ccba6bdab643e8b6fd33ac0654aef8333/action.yml)
- [softprops/action-gh-release v3.1.1](https://github.com/softprops/action-gh-release/blob/4b16ca36ffa01f3b44351ceb81325d21f48602d5/action.yml)

## 2. 准备版本

更新 `pyproject.toml` 中的 `version`，同步 `CHANGELOG.md`、`README.md`、`docs/USER_GUIDE.md`、本页及工作流发布正文中的版本和链接。便携包的 SHA256 只写入 Release 描述，不写进 README / USER_GUIDE，避免文档被打进便携包后出现自引用哈希。

```bash
VERSION='x.y.z'
TAG="v$VERSION"
REPO='boris007/caj2pdf-py'

uv lock --check
uv run --locked --group packaging pytest -q tests/unit/test_app_version.py tests/unit/test_portable.py
git add pyproject.toml uv.lock CHANGELOG.md README.md docs/USER_GUIDE.md docs/RELEASE.md packaging/caj2pdf.iss .github/workflows/release.yml
git commit -m "chore(release): prepare $TAG"
git tag -a "$TAG" -m "Release $TAG"
git checkout "$TAG"
```

提前同步 uv.lock 中本项目的版本和安装包默认版本。源码运行时从项目的 `pyproject.toml` 读取版本，安装和冻结版本使用分发元数据。构建脚本会检查元数据与两个启动器的版本。便携包校验还会读取 ZIP 内应用的 `METADATA`，检查项目名和版本号。先创建本地标签并检出，可确保最终发布产物确实来自该标签对应的提交。若后续校验失败，删除本地标签修正后再重建：

```bash
git tag -d "$TAG"
```

## 3. 同步依赖、校验与构建

在标签对应的干净工作区中执行：

```powershell
uv sync --locked --group packaging
uv run --locked --group packaging ruff check .
uv run --locked --group packaging mypy
uv run --locked --group packaging pytest -q
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build_windows.ps1 -Clean -SkipInstaller
```

构建产物位于 `dist/`：

- `caj2pdf-py-<version>-win64-portable.zip`：唯一上传到 CNB Release 的附件。
- `SHA256SUMS.txt`：本地候选包校验清单，不上传到 CNB；CNB 发布说明使用从 GitHub 正式包中核对的 SHA256。

`SHA256SUMS.txt` 由构建脚本以 LF 换行写出，可直接用于 Linux / Git Bash 的 `sha256sum -c`。

## 4. 便携包验收

以下命令只用于可信的本地构建。先核对 ZIP 内部目录、启动程序、依赖、版本元数据、禁带文件和 SHA-256，再从压缩包解压运行。合成样例覆盖中文及空格路径、文档识别、PDF 转换、缺少字体时的输出保护，以及回环 Web 首页和便携数据目录。

```powershell
uv run --locked --group packaging pytest -q tests/unit/portable_smoke.py
```

### 手动补充验证

在新终端中临时移除 Python 路径，确认冻结产物不依赖系统 Python：

```powershell
$env:PATH = "C:\Windows\System32;C:\Windows"
Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue

.\dist\caj2pdf-py\caj2pdf-py.exe --version
.\dist\caj2pdf-py\caj2pdf-py.exe convert --help
```

两条命令都必须成功。完成后关闭该终端或恢复 `PATH`。

### 安装与卸载回归

在 GitHub 默认分支的 Release Windows 工作流中手动运行一次，可在托管的 Windows 临时环境预检安装包。手动运行只构建和校验，正式发布只接受匹配版本的标签推送。测试会校验安装包摘要，并在两个不同目录中模拟新安装和 PATH 已有相同目录的情况。卸载后应保留用户文件和原有 PATH。请勿在个人电脑执行此安装测试。

原 v0.1.0 安装版把整个安装目录列为卸载删除目标。升级或卸载前请将自有文件另行备份。v0.1.1 不再添加整目录清理规则，并以新日志替换旧规则。旧版独有的文件可能仍保留，需要用户确认后再处理。卸载时若主动选择清理本地队列和设置，该选项仍然有效。

## 5. 发布 GitHub 附件并准备 CNB 镜像

先核实两个远端均为项目本人所有，且原有分支可快进。以下示例假定 GitHub 对应 github、CNB 对应 origin，当前发布提交已通过两个站点的主分支校验，且获得发布授权。将本地同一个带注释的标签推送到两站。GitHub 的发布工作流会根据标签构建。请勿移动旧标签或重新覆盖已公开的同名附件。

```bash
set -eu
git push github "$TAG"
git push origin "$TAG"
```

等待 [GitHub 发布工作流](https://github.com/borisxxz/caj2pdf-py/actions/workflows/release.yml) 成功。在受信任的本地、版本匹配的源码目录中，用 Python 3.11 或更新版本运行以下只读校验。两个独立回读目录都使用新的临时位置。CNB 的上传输入固定为刚下载并校验的文件。

```bash
CHECK_DIR="$(mktemp -d)"
GH_DIR="$CHECK_DIR/github"
CNB_DIR="$CHECK_DIR/cnb"
mkdir "$GH_DIR" "$CNB_DIR"
PORTABLE_NAME="caj2pdf-py-$VERSION-win64-portable.zip"
RELEASE_URL="https://github.com/borisxxz/caj2pdf-py/releases/download/$TAG"
for FILE in "$PORTABLE_NAME" SHA256SUMS.txt; do
  curl -fLsS -o "$GH_DIR/$FILE" "$RELEASE_URL/$FILE"
done
python packaging/verify_portable.py --dist "$GH_DIR" --tag "$TAG"
ASSET="$GH_DIR/$PORTABLE_NAME"
PORTABLE_SHA256="$(awk -v name="$PORTABLE_NAME" '$2==name {print $1}' "$GH_DIR/SHA256SUMS.txt")"
```

任何校验失败都应停止发布。校验清单若同时包含安装包，脚本会按精确文件名提取便携 ZIP 的校验行。CNB 成功发布后，对同一个标签的重复运行应首先核实两站附件和摘要。

## 6. 创建 CNB Release

先从 Git 凭据运行时读取令牌：

```bash
TOKEN="$(printf 'protocol=https\nhost=cnb.cool\n\n' | git credential fill | sed -n 's/^password=//p')"
test -n "$TOKEN" || { echo '未找到 CNB 凭据' >&2; exit 1; }
```

创建 Release：

```bash
RELEASE_BODY="$(cat <<EOF
caj2pdf-py $VERSION — Windows 便携版（无需安装 Python）

## v0.1.5 · 批处理文件名与下载保护

**升级前请退出所有实例，备份原件、转换结果和便携版的整个 data 文件夹。** v0.1.4 可能将原文件名中的 {format} 或 {date} 再次展开。例如转换 report-{format}.pdf 时，选择「覆盖」可能替换同目录的 report-PDF.pdf。旧版请改用「自动重命名」。升级无法恢复已丢失的文件。

- 批处理只展开命名规则中的占位符，保留原文件名中的花括号。选择「覆盖」仍可能替换同名旧结果。
- 网页整批下载结束、中断或取消时，程序会尝试清理本次生成的临时 ZIP。旧版遗留的临时包请在退出程序后逐一核对。

## 下载
- $PORTABLE_NAME

## 使用
1. 将便携包解压到新的可写目录。
2. 双击 caj2pdf-gui.exe 打开桌面窗口。
3. 命令行使用 caj2pdf-py.exe，例如：caj2pdf-py.exe convert 论文.caj -o 论文.pdf

窗口标题、命令行 --version 和启动器属性都能查看版本。数据保存在同级 .\data 目录。请在删除解压文件夹前备份所需文件。

## v0.1.5 · Batch filenames and download cleanup

**Close all instances and back up your originals, results and portable data folder before upgrading.** In v0.1.4, converting report-{format}.pdf with Overwrite could replace a neighboring report-PDF.pdf. Use Rename on older versions. Upgrading cannot recover lost files.

- Batch conversion preserves literal {format} and {date} in source names. Overwrite can still replace existing results of the same name.
- Web batch downloads now attempt to remove their temporary ZIP on completion, error or cancellation. Check any leftover archives from older versions individually after closing the app.

Verify the ZIP against the digest below, extract it to a new directory and open caj2pdf-gui.exe. Check the version in the title or launcher properties. For native text pages, check the font path in Settings, save and retry. Fonts are not bundled.

## SHA256
$PORTABLE_SHA256  $PORTABLE_NAME

## 说明
- C8 / HN-B 原生文字页需要外部字体。可在「设置」中检查字体路径，保存后重试。
- 转换规则参照 caj2pdf-rust（MIT）实现；全程本地离线处理，不附带字体与样例文档。
- 完整说明见仓库 docs/USER_GUIDE.md。
EOF
)"

RELEASE_JSON="$(jq -n \
  --arg tag "$TAG" \
  --arg name "caj2pdf-py $VERSION" \
  --arg body "$RELEASE_BODY" \
  '{tag_name:$tag,name:$name,body:$body,draft:false,prerelease:false,make_latest:"true"}')"

RESP="$(curl -fsS -X POST "https://api.cnb.cool/$REPO/-/releases" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/json" \
  -H "Content-Type: application/json" \
  --data-binary "$RELEASE_JSON")"

RELEASE_ID="$(printf '%s' "$RESP" | jq -r '.id')"
test -n "$RELEASE_ID" && test "$RELEASE_ID" != null
```

注意：

- 响应中的 `id` 是 JSON 字符串，应按字符串保存。
- 若同一标签的 Release 已存在，可改用 `GET /$REPO/-/releases/tags/$TAG` 获取现有 `id`，不要重复创建。
- 请求应携带 `Accept: application/json`。
- Release 描述应包含便携包文件名、解压使用方法、字体提示和便携包 SHA256。
- 已发布附件请勿覆盖。若需要修正已有说明中的错误校验值，请通过 `PATCH /$REPO/-/releases/$RELEASE_ID` 更新发布说明并重新核对附件。

## 7. 上传发布附件

只对便携包执行“获取上传地址 → PUT 文件 → 确认上传”：

```bash
python packaging/verify_portable.py --dist "$GH_DIR" --tag "$TAG"
NAME="$(basename "$ASSET")"
SIZE="$(stat -c %s "$ASSET")"

UPLOAD_JSON="$(jq -n \
  --arg name "$NAME" \
  --argjson size "$SIZE" \
  '{asset_name:$name,size:$size,overwrite:false}')"

RESP="$(curl -fsS -X POST \
  "https://api.cnb.cool/$REPO/-/releases/$RELEASE_ID/asset-upload-url" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/json" \
  -H "Content-Type: application/json" \
  --data-binary "$UPLOAD_JSON")"

UPLOAD_URL="$(printf '%s' "$RESP" | jq -r '.upload_url')"
VERIFY_URL="$(printf '%s' "$RESP" | jq -r '.verify_url')"
test -n "$UPLOAD_URL" && test "$UPLOAD_URL" != null
test -n "$VERIFY_URL" && test "$VERIFY_URL" != null

curl -fS -X PUT --upload-file "$ASSET" "$UPLOAD_URL"
curl -fS -X POST "$VERIFY_URL" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/json"
```

便携包必须完成最后的 `verify_url` 请求，否则附件可能不会显示在 Release 页面。

## 8. 验证发布结果

从 CNB 独立回读便携包，比较文件名与文件内容，并核对发布说明的哈希。若已有额外附件，先确认其用途，禁止按名称批量删除。

```bash
NAME="$PORTABLE_NAME"
curl -fLsS -o "$CNB_DIR/$NAME" \
  "https://cnb.cool/$REPO/-/releases/download/$TAG/$NAME"
python packaging/verify_portable.py --dist "$GH_DIR" --tag "$TAG" --mirror "$CNB_DIR/$NAME"

curl -fsS \
  -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/json" \
  "https://api.cnb.cool/$REPO/-/releases/tags/$TAG" \
  | jq -e --arg name "$NAME" --arg hash "$PORTABLE_SHA256" \
    '([.assets[].name] == [$name]) and (.body | contains($hash))'
```

同时打开发布页，确认标签、说明和便携包附件均正常：

https://cnb.cool/boris007/caj2pdf-py/-/releases/tag/$TAG

## 9. 清理

```bash
git checkout main
unset TOKEN
printf '请确认并清理本次使用的临时目录 %s\n' "$CHECK_DIR"
```

若本次从其他分支发版，请改回对应分支。

如令牌曾意外进入终端输出或 shell 历史，应及时清理。不要提交 `dist/`、`build/` 或任何包含凭据的临时文件。

## 10. 故障排查

| 现象 | 处理 |
| --- | --- |
| 不需要安装包却构建了 setup.exe | 确认构建命令带有 `-SkipInstaller`。 |
| 冒烟测试提示缺少 Python | 说明冻结产物仍依赖系统 Python，不要发布；检查 PyInstaller 配置。 |
| 创建 Release 返回 401 / 403 | 检查 CNB 凭据是否有效，以及是否具有 `repo-release:rw` 权限。 |
| Release 请求返回 406 | 确认请求携带 `Accept: application/json`。 |
| 上传后附件不显示 | 确认 PUT 上传后已带认证调用 `verify_url`。 |
| `SHA256SUMS.txt` 校验失败 | 确认文件未被编辑器转换成 CRLF；构建脚本写出的是 LF。 |
| 推送标签后没有自动发布 | cnb.cool 不会运行 `.github/workflows/release.yml`，需按本文手动发布。 |

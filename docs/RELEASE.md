# caj2pdf-py 发布维护指南

本文说明如何为 caj2pdf-py 构建 Windows 发布包，并通过 CNB OpenAPI 手动创建 Release。

- 仓库：https://cnb.cool/boris007/caj2pdf-py
- Release 列表：https://cnb.cool/boris007/caj2pdf-py/-/releases
- 当前 Release：https://cnb.cool/boris007/caj2pdf-py/-/releases/tag/v0.1.0
- CNB OpenAPI 规范：https://api.cnb.cool/swagger.json

> **重要**：仓库中的 `.github/workflows/release.yml` 是 GitHub Actions 语法，在 cnb.cool 上不会运行。当前发布需要按本文手动完成。

## 1. 前置条件

- Windows 构建环境。
- 已安装 `uv`、Git、PowerShell 和 `curl`。
- 本文 Bash 示例还需要 `jq`（Git Bash 或 WSL 均可）。
- 发布便携版无需 Inno Setup；只有需要额外生成安装包时才需要 `ISCC.exe`。
- 具备仓库发布权限的 CNB 令牌，权限需包含 `repo-release:rw`。
  - 可复用 Git 凭据中 `host=cnb.cool` 的密码作为 Bearer token。
  - 只在运行时通过 `git credential fill` 读取，**不要**把令牌写入文档、脚本、仓库文件或 shell 历史。

## 2. 准备版本

更新 `pyproject.toml` 中的 `version`，并同步 `CHANGELOG.md`、`README.md` 和 `docs/USER_GUIDE.md` 中的版本号与 Release 下载链接。便携包的 SHA256 只写入 Release 描述，不写进 README / USER_GUIDE，避免文档被打进便携包后出现自引用哈希。随后提交版本变更：

```bash
VERSION='x.y.z'
TAG="v$VERSION"
REPO='boris007/caj2pdf-py'

git add pyproject.toml CHANGELOG.md
git commit -m "chore(release): prepare $TAG"
git tag -a "$TAG" -m "Release $TAG"
git checkout "$TAG"
```

先创建本地标签并检出，可确保最终发布产物确实来自该标签对应的提交。若后续校验失败，删除本地标签修正后再重建：

```bash
git tag -d "$TAG"
```

## 3. 同步依赖、校验与构建

在标签对应的干净工作区中执行：

```powershell
uv sync --group packaging
uv run ruff check .
uv run mypy
uv run pytest -q
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build_windows.ps1 -Clean -SkipInstaller
```

构建产物位于 `dist/`：

- `caj2pdf-py-<version>-win64-portable.zip`：唯一上传到 Release 的附件。
- `SHA256SUMS.txt`：仅在本地用于校验，不上传到 Release；把其中的便携包 SHA256 写进 Release 描述。

`SHA256SUMS.txt` 由构建脚本以 LF 换行写出，可直接用于 Linux / Git Bash 的 `sha256sum -c`。

## 4. 无 Python 冒烟测试

在新终端中临时移除 Python 路径，确认冻结产物不依赖系统 Python：

```powershell
$env:PATH = "C:\Windows\System32;C:\Windows"
Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue

.\dist\caj2pdf-py\caj2pdf-py.exe --version
.\dist\caj2pdf-py\caj2pdf-py.exe convert --help
```

两条命令都必须成功。完成后关闭该终端或恢复 `PATH`。

## 5. 推送提交与标签

确认构建和冒烟测试均通过后。以下命令假设版本提交位于 `main`；若从其他分支发版，请将 `main` 替换为实际分支：

```bash
git push origin main
git push origin "$TAG"
```

不要移动已发布版本的标签。若发布内容有误，应发布新版本，而不是复用旧标签。

## 6. 创建 CNB Release

先从 Git 凭据运行时读取令牌：

```bash
TOKEN="$(printf 'protocol=https\nhost=cnb.cool\n\n' | git credential fill | sed -n 's/^password=//p')"
test -n "$TOKEN" || { echo '未找到 CNB 凭据' >&2; exit 1; }
```

创建 Release：

```bash
PORTABLE_NAME="caj2pdf-py-$VERSION-win64-portable.zip"
PORTABLE_SHA256="$(awk '{print $1}' dist/SHA256SUMS.txt)"

RELEASE_BODY="$(cat <<EOF
caj2pdf-py $VERSION — Windows 便携版（无需安装 Python）

## 下载
- $PORTABLE_NAME

## 使用
1. 将便携包解压到任意可写目录。
2. 双击 caj2pdf-gui.exe 打开桌面窗口。
3. 命令行使用 caj2pdf-py.exe，例如：caj2pdf-py.exe convert 论文.caj -o 论文.pdf

数据保存在同级 .\data 目录；不再使用时直接删除整个解压文件夹即可。

## SHA256
$PORTABLE_SHA256  $PORTABLE_NAME

## 说明
- C8 / HN-B 原生文字页需要外部字体；已安装 CAJViewer 时会自动探测。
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
- 覆盖已有 Release 的便携包后，必须通过 `PATCH /$REPO/-/releases/$RELEASE_ID` 同步更新描述中的 SHA256；只重新上传文件会导致描述与产物不一致。

## 7. 上传发布附件

只对便携包执行“获取上传地址 → PUT 文件 → 确认上传”：

```bash
ASSET="dist/caj2pdf-py-$VERSION-win64-portable.zip"
NAME="$(basename "$ASSET")"
SIZE="$(stat -c %s "$ASSET")"

UPLOAD_JSON="$(jq -n \
  --arg name "$NAME" \
  --argjson size "$SIZE" \
  '{asset_name:$name,size:$size,overwrite:true}')"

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

上传后清理非便携附件（如有），确保 Release 只保留便携包：

```bash
ASSETS_JSON="$(curl -fsS \
  -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/json" \
  "https://api.cnb.cool/$REPO/-/releases/$RELEASE_ID")"

for ASSET_ID in $(printf '%s' "$ASSETS_JSON" | jq -r --arg keep "$NAME" '(.assets // [])[] | select(.name != $keep) | .id'); do
  curl -fS -X DELETE \
    "https://api.cnb.cool/$REPO/-/releases/$RELEASE_ID/assets/$ASSET_ID" \
    -H "Authorization: Bearer $TOKEN" \
    -H "Accept: application/json"
done
```

## 8. 验证发布结果

重新下载便携包并与本地校验和比对：

```bash
CHECK_DIR="$(mktemp -d)"

NAME="caj2pdf-py-$VERSION-win64-portable.zip"
curl -fLsS -o "$CHECK_DIR/$NAME" \
  "https://cnb.cool/$REPO/-/releases/download/$TAG/$NAME"

EXPECTED_SHA256="$(awk -v name="$NAME" '$2==name {print $1}' dist/SHA256SUMS.txt)"
(cd "$CHECK_DIR" && printf '%s  %s\n' "$EXPECTED_SHA256" "$NAME" | sha256sum -c -)

curl -fsS \
  -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/json" \
  "https://api.cnb.cool/$REPO/-/releases/tags/$TAG" \
  | jq -e --arg name "$NAME" '([.assets[].name] == [$name])'
```

同时打开发布页，确认标签、说明和便携包附件均正常：

https://cnb.cool/boris007/caj2pdf-py/-/releases/tag/$TAG

## 9. 清理

```bash
git checkout main
unset TOKEN
rm -rf "$CHECK_DIR"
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

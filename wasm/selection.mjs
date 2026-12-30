export const limit = 128 * 1024 * 1024;
const roles = { cjk: "中日韩字体", latin: "拉丁字体" };

// Inspect only metadata while selecting. The Worker gets files on conversion only.
export function selection(document, cjk, latin) {
  if (!cjk && !latin) return { fonts: false };
  const fonts = { cjk, latin };
  for (const [role, label] of Object.entries(roles)) {
    const file = fonts[role];
    if (!file) return { role, error: `请补选${label}，或清空字体后继续。` };
    if (!file.size || !/\.(ttf|otf|ttc)$/i.test(file.name)) {
      return { role, error: `${label}需使用非空 TTF、OTF 或 TTC 文件。` };
    }
  }
  if (document.size + cjk.size + latin.size > limit) {
    return { error: "文档与字体合计超过 128 MiB，请换用较小的文件或清空字体。" };
  }
  return { fonts };
}

export async function checkHeaders(fonts, signal) {
  for (const [role, label] of Object.entries(roles)) {
    let bytes;
    try {
      bytes = await fonts[role].slice(0, 12).arrayBuffer();
    } catch {
      return { role, error: `无法读取${label}，请重新选择。` };
    }
    signal.throwIfAborted();
    // sfnt TrueType, OTTO, ttcf and legacy TrueType. The engine validates all tables.
    if (bytes.byteLength !== 12 ||
        ![0x00010000, 0x4f54544f, 0x74746366, 0x74727565].includes(new DataView(bytes).getUint32(0))) {
      return { role, error: `${label}文件头无效，请重新选择。` };
    }
  }
}

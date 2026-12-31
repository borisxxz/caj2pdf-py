"""Build the pinned caj2pdf-rust WebAssembly and its offline JS adapters."""

import argparse
import hashlib
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path, PurePosixPath

COMMIT = "5d5b3e4c6d6a1014b9a5c0ed70b9ef30634728e5"
URL = f"https://codeload.github.com/rwv/caj2pdf-rust/tar.gz/{COMMIT}"
SHA256 = "5eac860f4ae4ecf481545bf3d60a12e61b428c089684102975fcb2ba65b825ca"
TARGET = "wasm32-unknown-unknown"
MODULE = "caj2pdf_wasm.wasm"
WORKER = "internal/worker-preflight-v2.mjs"
ADAPTERS = (
    "browser.mjs", "browser.d.mts", "node.mjs", "node.d.mts", "io.mjs", "io.d.mts",
    "internal/run.mjs", "internal/spool-write.mjs", "internal/worker.mjs",
)


def unpack(data: bytes, root: Path) -> None:
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError("Unexpected source archive SHA-256. No source has been used.")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            if not member.isfile():
                continue
            path = PurePosixPath(member.name).relative_to(f"caj2pdf-rust-{COMMIT}")
            if ".." in path.parts or "\\" in str(path) or ":" in str(path):
                raise ValueError("Unexpected source path")
            # Skip test documents, font assets and the CLI's resource downloader.
            if not (
                str(path) in ("Cargo.toml", "Cargo.lock", "LICENSE", "README.md")
                or (path.parts[0] == "crates" and path.name == "Cargo.toml")
                or (path.parts[0] == "crates" and "src" in path.parts and path.suffix == ".rs")
                or (path.parts[0] == "js" and str(path.relative_to("js")) in ADAPTERS)
            ):
                continue
            output = root / path
            output.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                raise ValueError(f"Missing source file {path}")
            with source, output.open("xb") as dest:
                shutil.copyfileobj(source, dest)


def guard_hnb_text(root: Path) -> None:
    """Adapt only the verified temporary sources, before compiling the WASM."""
    route = root / "crates/caj2pdf-core/src/hnc8/compose/route.rs"
    bridge = root / "crates/caj2pdf-wasm/src/bridge.rs"

    def replace_once(path: Path, old: str, new: str) -> None:
        text = path.read_text(encoding="utf-8")
        if text.count(old) != 1:
            raise ValueError(f"Unexpected native text routing in {path.name}")
        path.write_text(text.replace(old, new), encoding="utf-8", newline="\n")

    # Keep the upstream bounded page/descriptor walk for every HN-B mode.
    # An unknown mode is harmless for JPEG-only rows, but the image composer
    # ignores *all* HN-B text, even with explicit fonts.
    replace_once(
        route,
        "Ok(reader) if !admits_native_mode(reader.header())",
        "Ok(reader) if reader.header().variant != Variant::HnB\n"
        "            && !admits_native_mode(reader.header())",
    )
    replace_once(
        route,
        "if reader.header().variant == Variant::HnB {",
        """if reader.header().variant == Variant::HnB {
            if !admits_native_mode(reader.header()) {
                return Err(At::page(reader.header(), page).error(
                    Hnc8Stage::Preflight, unsupported("unsupported HN-B native text mode"),
                ));
            }""",
    )
    # Distinguish unsupported text from a failed read without overloading a
    # source-provided u32 mode value. Also let the Worker reject old binaries.
    replace_once(
        bridge,
        "/// Probe native font mode:",
        """#[unsafe(no_mangle)]
pub extern "C" fn caj2pdf_hnb_text_guard() -> u32 { 2 }

/// Probe native font mode:""",
    )
    replace_once(
        bridge,
        "            Ok(None) => 0,\n            Err(_) => -1,",
        '            Ok(None) => 0,\n'
        '            Err(e) if e.reason == "unsupported HN-B native text mode" => -2,\n'
        '            Err(_) => -1,',
    )


def offline_adapter(name: str, source: str) -> str:
    # This exact revision loads a separate 58.6 MiB font pack on demand.
    # Keep the bounded native text probe, but never load the external font pack.
    # Passing a mixed HN-B page to image-only composition can silently drop text.
    if name == "internal/worker.mjs":
        imports = source.index("import { loadFontPack }")
        source = source[:imports] + source[source.index("import { FORMATS }", imports):]
        source = source.replace(" && config.bundledFonts", "")
        start = source.index("  if (operation === \"convert\" && fonts == null")
        source = source[:start] + """  if (exports.caj2pdf_hnb_text_guard?.() !== 2) {
    throw new Error("Outdated wasm/pkg");
  }
""" + source[start:]
        probe = source.index("const mode = exports.caj2pdf_native_font_mode")
        start = source.index("    if (mode === 1 || mode === 3) {", probe)
        # Error kinds 16 (HNC8) and 5 (IO) follow internal/run.mjs at COMMIT.
        guard = """    if (mode === -2 && hostFailure == null) {
      return { error: { kind: 16, message: "unsupported HN-B native text mode" } };
    }
    if (hostFailure != null || ![0, 1, 3].includes(mode)) {
      return { error: { kind: 5, message: "native font preflight failed" }, hostFailure };
    }
    if (mode === 1 || mode === 3) {
      return { error: { kind: 16, message: "native C8/HN-B text requires explicit local fonts" } };
    }
  }
"""
        source = source[:start] + guard + source[source.index("  if (fonts != null) {", start):]
    elif name == "internal/run.mjs":
        source = source.replace("        bundledFonts: options?.hnc8?.fonts !== false,\n", "")
    elif name in ("browser.mjs", "node.mjs"):
        # Refuse preflight-less packages and never pick up a stale image-only Worker.
        if source.count("./internal/worker.mjs") != 1:
            raise ValueError(f"Unexpected Worker path in {name}")
        source = source.replace("./internal/worker.mjs", f"./{WORKER}")
        source += "\nexport const NATIVE_FONT_PREFLIGHT = true;\n"
        source += "export const HNB_TEXT_GUARD = 2;\n"
    elif name in ("browser.d.mts", "node.d.mts"):
        source += "\nexport declare const NATIVE_FONT_PREFLIGHT: true;\n"
        source += "export declare const HNB_TEXT_GUARD: 2;\n"
    elif name == "io.d.mts":
        source = source.replace(
            "Native C8/HN-B text uses the bundled font preset by default.",
            "Native C8/HN-B text requires explicit fonts in this build.",
        ).replace(
            "Omit for bundled defaults, supply fonts to override, "
            "or false to disable automatic fonts.",
            "Supply authorized local fonts. No automatic font pack is included.",
        )
    if any(marker in source for marker in ("bundledFonts", "loadFontPack", "FONT_PACK")):
        raise ValueError(f"Unexpected reference to automatic font loading in {name}")
    return source


def package(source: Path, module: Path, output: Path) -> None:
    with module.open("rb") as stream:
        if stream.read(8) != b"\x00asm\x01\x00\x00\x00":
            raise ValueError("Invalid WebAssembly output")
    (output / "internal").mkdir(parents=True)
    for name in ADAPTERS:
        text = (source / "js" / name).read_text(encoding="utf-8")
        target = WORKER if name == "internal/worker.mjs" else name
        (output / target).write_text(offline_adapter(name, text), encoding="utf-8", newline="\n")
    shutil.copyfile(source / "LICENSE", output / "LICENSE")
    shutil.copyfile(module, output / MODULE)


def cargo_environment() -> dict[str, str]:
    env = os.environ.copy()
    # Resolve relative caches before switching to the temporary source tree.
    home = Path(env.get("CARGO_HOME") or Path.home() / ".cargo").resolve()
    env["CARGO_HOME"] = str(home)
    # Rust embeds dependency paths in panic locations. Pass the remap as one
    # argument even for paths with spaces, preserving Cargo's flag precedence.
    flags = env.get("CARGO_ENCODED_RUSTFLAGS")
    if flags is None:
        flags = "\x1f".join(env.get("RUSTFLAGS", "").split())
    remap = f"--remap-path-prefix={home}=/cargo"
    env["CARGO_ENCODED_RUSTFLAGS"] = f"{flags}\x1f{remap}" if flags else remap
    return env


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--archive", type=Path, help="local copy of the pinned tar.gz")
    parser.add_argument("--offline", action="store_true", help="use only cached Cargo dependencies")
    parser.add_argument("--output", type=Path, default=Path(__file__).parent / "pkg")
    args = parser.parse_args()
    if args.offline and args.archive is None:
        parser.error("--offline requires --archive")
    output = args.output.absolute()
    if output.exists() or output.is_symlink():
        parser.error(f"Output already exists. Choose an unused --output directory: {output}")
    if args.archive is None:
        with urllib.request.urlopen(URL, timeout=90) as response:
            data = response.read(8 * 1024 * 1024)
    else:
        with args.archive.open("rb") as archive:
            data = archive.read(8 * 1024 * 1024)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".build-", dir=output.parent) as work:
        source = Path(work) / "source"
        unpack(data, source)
        guard_hnb_text(source)
        target = Path(work) / "target"
        cargo = [
            "cargo", "build", "--release", "--locked", "--all-features", "-j1",
            "-p", "caj2pdf-wasm", "--target", TARGET, "--target-dir", str(target),
        ]
        if args.offline:
            cargo.append("--offline")
        subprocess.run(cargo, cwd=source, check=True, env=cargo_environment())
        staged = Path(work) / "pkg"
        package(source, target / TARGET / "release" / MODULE, staged)
        # On POSIX rename can replace an empty directory created during compilation.
        if output.exists() or output.is_symlink():
            parser.error(f"Output appeared during the build: {output}")
        staged.rename(output)
    print(f"Built {output / MODULE} from {COMMIT}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as exc:
        raise SystemExit(
            f"Build failed: {exc}\n"
            "Check the pinned source archive, Cargo and wasm32-unknown-unknown target. "
            "For --offline, provide --archive and cache the locked dependencies first."
        ) from None

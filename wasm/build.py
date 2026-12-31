"""Build the pinned caj2pdf-rust WebAssembly and its offline JS adapters."""

import argparse
import hashlib
import io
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
WORKER = "internal/worker-preflight.mjs"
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


def offline_adapter(name: str, source: str) -> str:
    # This exact revision loads a separate 58.6 MiB font pack on demand.
    # Keep the bounded native text probe, but never load the external font pack.
    # Passing a mixed HN-B page to image-only composition can silently drop text.
    if name == "internal/worker.mjs":
        imports = source.index("import { loadFontPack }")
        source = source[:imports] + source[source.index("import { FORMATS }", imports):]
        source = source.replace(" && config.bundledFonts", "")
        probe = source.index("const mode = exports.caj2pdf_native_font_mode")
        start = source.index("    if (mode === 1 || mode === 3) {", probe)
        # Error kinds 16 (HNC8) and 5 (IO) follow internal/run.mjs at COMMIT.
        guard = """    if (hostFailure != null || ![0, 1, 3].includes(mode)) {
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
    elif name in ("browser.d.mts", "node.d.mts"):
        source += "\nexport declare const NATIVE_FONT_PREFLIGHT: true;\n"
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
        target = Path(work) / "target"
        cargo = [
            "cargo", "build", "--release", "--locked", "--all-features", "-j1",
            "-p", "caj2pdf-wasm", "--target", TARGET, "--target-dir", str(target),
        ]
        if args.offline:
            cargo.append("--offline")
        subprocess.run(cargo, cwd=source, check=True)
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

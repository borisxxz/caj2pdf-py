# Changelog

All notable changes to `caj2pdf-py` are documented here.

## [Unreleased]

## [0.2.0] - 2026-12-31

**Check earlier HN-B PDFs against their originals, especially pages with images.**
Some older conversions could omit text while retaining images. Keep the original
documents and regenerate affected PDFs when the text mode is supported.

- Python and WebAssembly now stop when an unsupported HN-B mode declares text on
  any page. Image-only documents remain supported. HN-B mode 0 supports some
  text-only pages. Mixed text and images in mode 0 remain unsupported.
- The CLI and batch converter can pair installed CJK and Latin fonts for native
  HN-B and C8 text when no explicit fonts or presets are available. See the
  [font guide](docs/USER_GUIDE.md#installed-fonts) for priorities and opt-out.
- Use `add-bookmarks` to import a CAJ outline into a separate copy of an existing
  PDF with matching page order. The CLI also accepts an input path directly and
  supports staged PDF output to binary pipelines.
- Batch conversion retries numbered names when another file claims an output
  path. The queue also supports keyboard selection and a narrow layout.
- The [browser](wasm/README.md) and [Node.js](node/README.md) examples are
  available in the source tree and require a separate WASM build. Rebuild the
  entire `wasm/pkg/` after upgrading. Supply a CJK and Latin font pair for
  native text. The Windows downloads include the Python application.
- CI builds the WASM package on Linux and Windows and rejects skipped or empty
  integration suites. The release workflow verifies the ZIP and installer
  before publishing them from a separate job.

## [0.1.5] - 2026-12-30

**Close all instances and back up your originals, results and portable `data` folder before upgrading.** In v0.1.4, converting `report-{format}.pdf` with Overwrite could replace a neighboring `report-PDF.pdf`. Use Rename on older versions. Upgrading cannot recover lost files.

- Batch conversion preserves literal `{format}` and `{date}` in source names. Overwrite can still replace existing results of the same name.
- Web batch downloads now attempt to remove their temporary ZIP on completion, error or cancellation. Check any leftover archives from older versions individually after closing the app.
- The Windows installer now reports file and product versions.

## [0.1.4] - 2026-12-28

**Upgrading from 0.1.3** — Close all running copies and back up your originals,
results and the portable `data` folder before upgrading. Extract the ZIP into
a new directory. Earlier builds could start unrelated jobs when retrying one
file or delete other files in a web task's folder during cleanup.

- Retrying a task now checks its source again and leaves unrelated waiting
  jobs alone. This prevents a retry under Overwrite from replacing another
  waiting task's output. Queue dispatch reads only the next eligible jobs.
- Removing or expiring a web task preserves sibling files and local inputs
  still registered in the same queue. Back up existing documents before
  clearing old queues. This update cannot restore previously deleted files.
- A second scheduler cannot recover a live queue. A cancellation accepted
  before publication keeps the previous output, even after a database wait.
  Desktop outputs that collide with a managed web result get a numbered name.
- Opening a copied queue preserves temporary files that may still belong to
  another instance. Review the original paths before starting a copied queue.
  Independent queues and CLI `--force` do not share input protection.
- The desktop window, browser workspace, CLI and Windows launcher properties
  show the application version. Settings can check a font path before retrying.
  The queue keeps status columns visible when errors are long.
- Portable verification checks the project name and version inside the ZIP
  against the expected release, even when the checksum and filename match.

## [0.1.3] - 2026-12-27

- In 0.1.2, batch Overwrite could replace another queued input PDF when an
  output used the same path. Upgrade before running such batches.
- Batch selections are registered together. Before saving, Overwrite checks
  the input paths still in this queue, including completed jobs and files
  added during conversion. A conflicting result gets a free numbered name.
- Ordinary outputs and files outside this queue can still be replaced.
  This change does not restore overwritten files or change CLI `--force`.

## [0.1.2] - 2026-12-26

- Batch conversion reports unavailable output directories as retryable failures.
- Concurrent jobs using the same output name respect Skip and Rename at the point
  of publication, including when another worker finishes during conversion.

## [0.1.1] - 2026-12-26

- Batch conversion now resolves blank font settings when a native text page needs
  fonts, checking CAJ2PDF_FONT_DIRS before the local CAJViewer installation.
  Existing explicit selections remain authoritative.
- Missing fonts now produce actionable CLI and GUI guidance. Image-only documents
  and PDFs do not require a font directory.
- Portable builds exclude local installation metadata and validate the packaged
  runtime, launchers, file list and SHA-256. The same ZIP is used on both sites.
- Windows uninstall now preserves user-added files and pre-existing PATH entries.
  Move personal files out of the install folder before removing or upgrading the
  original 0.1.0 installer. Portable copies have no uninstaller.

## [0.1.0] - 2026-12-06

Initial full pure-Python release ported from MIT-licensed `caj2pdf-rust` (v0.8.1).
Zero document fonts and zero document samples are bundled or distributed.

### Added
- **Format inspection (`inspect`)**: recognizes `CAJ`, `HN` (`HN-A` / `HN-B`), `KDH`, `C8`, `PDF`, `NH`, `TEB`, and `CAA`; reports page counts, outlines/bookmarks, and diagnostic page structures in text or fixed-order JSON (`schema_version = 1`).
- **Document conversion (`convert`)**:
  - **CAJ (`CAJ\0`)**: strict page-table & 308-byte GB18030 outline parsing, streaming PDF fragment reconstruction, `/Pages` tree synthesis (CAJViewer Letter fallback), lossless corruption recovery, and `--allow-damaged` blank-page substitution (exit code `3`).
  - **PDF & TTKN**: structural validation, byte-identical clean PDF passthrough, footer/EOF metadata stripping, incremental repair, and offline AESV2 decryption via `--ttkn-response-file`.
  - **KDH**: header/version verification and streaming 6-byte XOR (`FZHMEI`) decoding.
  - **HN-A & image C8**: streaming Type-0 JBIG1 (with Numba `@njit` kernel), Type-1/Type-2 JPEG passthrough, Type-3 JBIG2 (with Numba `@njit` kernel), deduplicated image descriptors, HN-A bookmarks, and C8 `CNKI_DOI`/`CNKI_URL` metadata.
  - **HN-B & C8 native text pages + URI links**: pure-Python ranged OpenType engine (TrueType subsetting, standalone/TTC full embedding excluding `DSIG`, CID-keyed CFF1 subsetting with Type 2 desubroutinization, horizontal band ornament detection), selectable `Type0`/`ToUnicode` PDF text, inline images (`bilevel_overlay`), vector rules/radicals/ornaments, C8 clickable `/Link` annotations, and `0xA661`/`U+E6C7 -> U+0403` `ActualText` visual substitution warnings.
- **Desktop (`gui`) & browser (`web`) batch workspace**:
  - Three-column NiceGUI interface backed by persistent SQLite WAL queue with crash recovery, atomic `.caj2pdf.tmp` writes, concurrency/naming/conflict controls, `allow_damaged` toggle, conversion warning logs, and light/dark/auto themes.
  - LAN password authentication, streaming upload size limits, retention cleanup, authenticated UTF-8 single-file downloads (`/api/download/{job_id}`), and collision-free batch ZIP downloads (`/api/download-all`).
- **Windows x64 standalone packaging (`packaging/`)**:
  - Dual launchers (`caj2pdf-gui.exe` windowed + `caj2pdf-py.exe` console) sharing one `_internal/` runtime (no Python required).
  - Inno Setup 6 per-user installer (`win64-setup.exe`) with clean uninstall (`/PURGEDATA` support) and portable ZIP (`win64-portable.zip` with `portable.flag`).
  - GitHub Actions CI (`.github/workflows/ci.yml`) and tag-triggered Windows release workflow (`.github/workflows/release.yml`).
  - Chinese user guide (`docs/USER_GUIDE.md`).

### Notes
- `NH`, `TEB`, and `CAA` formats are recognized and explicitly reported as unsupported (matching `caj2pdf-rust` v0.8.1).
- Native text pages require external OpenType fonts (auto-detected from installed CAJViewer `Resource\cajfonts` or `CAJ2PDF_FONT_DIRS`, or supplied via `--fonts` / `--font-<role>`).

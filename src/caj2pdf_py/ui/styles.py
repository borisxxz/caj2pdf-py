"""Shared, offline styles for the web and desktop conversion workspace."""

WORKSPACE_CSS = """
<style>
  :root {
    --caj-font: "Segoe UI Variable Text", "Microsoft YaHei UI", "PingFang SC",
      system-ui, sans-serif;
  }
  body {
    font-family: var(--caj-font);
    font-variant-numeric: tabular-nums;
  }
  .nicegui-content {
    padding: 0;
  }
  .caj-task-list .q-scrollarea__content {
    width: 100%;
    padding: 0;
  }
  .caj-tabular {
    font-variant-numeric: tabular-nums;
  }
  .caj-row-selected {
    background-color: rgba(29, 78, 216, 0.09) !important;
    border-left: 3px solid #1d4ed8 !important;
  }
  .body--dark .caj-row-selected {
    background-color: rgba(96, 165, 250, 0.16) !important;
    border-left: 3px solid #60a5fa !important;
  }
  .caj-upload-compact .q-uploader__header {
    padding: 8px 12px;
  }
  .caj-shell {
    --line: #dbe3ee;
    --accent: #1e40af;
    --wash: #eef4ff;
    --panel: #fff;
    --muted: #475569;
    background: #f1f5f9;
    flex-wrap: nowrap;
  }
  .body--dark .caj-shell {
    --line: #334155;
    --accent: #93c5fd;
    --wash: #172846;
    --panel: #101b2d;
    --muted: #cbd5e1;
    background: #070e1b;
  }
  .caj-shell .caj-top, .caj-shell .caj-footer {
    background: var(--panel); border-color: var(--line);
  }
  .caj-shell .text-slate-400, .caj-shell .text-slate-500 { color: var(--muted); }
  .caj-shell .q-btn.bg-primary { background: #1e40af !important; }
  .caj-shell .q-btn.text-primary { color: var(--accent) !important; }
  .caj-top .q-btn, .caj-buckets button, .caj-detail .q-btn { min-height: 40px; border-radius: 9px; }
  .caj-mark { padding: 12px; border-radius: 12px; color: white; background: #1e40af; }
  .caj-heading { font-size: 15px; font-weight: 650; color: var(--accent); }
  .caj-workspace { padding: 14px; gap: 14px; }
  .caj-shell .caj-workspace > .nicegui-column {
    border: 1px solid var(--line);
    background: var(--panel);
    border-radius: 16px;
    box-shadow: 0 3px 9px #0f172a08;
    flex-wrap: nowrap;
  }
  .caj-buckets > :first-child { color: var(--muted); padding-top: 6px; }
  .caj-buckets [aria-pressed=true] { background: var(--wash); color: var(--accent); }
  .caj-queue { container-type: inline-size; overflow: hidden; }
  .caj-queue > :first-child { gap: 16px; border-color: var(--line); }
  .caj-queue .q-field__control { border-radius: 10px; }
  .caj-detail { gap: 0; overflow: auto; }
  .caj-detail > .caj-heading { padding: 17px 16px; border-bottom: 1px solid var(--line); }
  .caj-grid {
    display: grid !important;
    grid-template-columns: minmax(0,1fr) 84px 38px 38px 118px;
    gap: 8px;
  }
  .caj-grid > * { width: auto; min-width: 0; overflow-wrap: anywhere; }
  .caj-legend { background: var(--wash); color: var(--muted); border-color: var(--line); }
  .caj-doc { min-height: 62px; border-left: 3px solid transparent; padding-left: 13px; }
  .caj-doc button:first-child { padding-block: 6px; min-height: 44px; }
  .caj-doc button:first-child > * { display: block; }
  .caj-shell :focus-visible, .q-dialog :focus-visible {
    outline: 3px solid #3b82f6; outline-offset: 1px;
  }
  .caj-upload-compact { border: 2px dashed var(--accent); border-radius: 12px; box-shadow: none; }
  @container (max-width: 540px) {
    .caj-grid { grid-template-columns: minmax(0,1fr) 108px; padding-inline: 10px; }
    .caj-grid > :nth-child(n+2):nth-child(-n+4) { display: none; }
    .caj-doc button:first-child > :first-child { white-space: normal; overflow-wrap: anywhere; }
  }
  @media (max-width: 1120px), (max-height: 580px) {
    .caj-shell { height: auto; min-height: 100dvh; overflow: visible; }
    .caj-workspace { display: grid; grid-template-columns: minmax(0,1fr); flex: none; }
    .caj-workspace > .nicegui-column { width: 100%; height: auto; }
    .caj-workspace > .caj-queue { height: clamp(380px, 58vh, 650px); overflow-y: auto; }
    .caj-buckets { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); }
    .caj-buckets > :not(button[aria-pressed]) { grid-column: 1/-1; }
    .caj-buckets > .q-card { flex-direction: row; margin: 0; gap: 8px 18px; flex-wrap: wrap; }
    .caj-detail > .nicegui-column { flex: none; }
    .caj-top, .caj-footer { padding-inline: 14px; gap: 10px; }
    .caj-progress { flex-wrap: wrap; gap: 8px; }
    .caj-controls button, .caj-buckets button, .caj-detail button { min-height: 44px; }
  }
  @media (max-width: 640px) {
    .caj-workspace { gap: 8px; padding: 8px; }
    .caj-controls { gap: 6px; }
    .caj-controls button { padding-inline: 8px; }
    .caj-controls .q-separator, .caj-buckets .q-icon { display: none; }
    .caj-buckets { grid-template-columns: repeat(2,minmax(0,1fr)); }
    .caj-buckets button { padding: 6px; }
    .caj-buckets button .text-sm { font-size: 13px; }
    .caj-progress > :last-child { width: 100%; }
  }
  @media (prefers-reduced-motion: reduce) {
    .caj-shell *, .q-dialog * {
      transition-duration: 0s !important; animation-duration: 0s !important;
    }
  }
</style>
"""

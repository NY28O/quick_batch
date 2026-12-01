# Quick Batch 桌面工作台实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 `quick_batch` 上交付一个 PySide6 Windows 桌面工作台，完成批次准备、网关能力检查、自动并发提交、整批恢复、导出和资源管理。

**Architecture:** 新增桌面应用层和批次领域层，保留 `batch_image` 的 HTTP provider、请求状态和导出实现。批次快照冻结原图库候选、提示词和请求参数；每次提交运行单独保存模型、透明背景、调度策略和状态。原始返回、恢复稿、对照稿和导出文件分别登记，资源目录只在首次写入时创建。

**Tech Stack:** Python 3.10+、PySide6/Qt Widgets、Pillow、现有 `batch_image.provider`、`batch_image.runner`、`batch_image.export`、PyInstaller。

**Spec:** `docs/Quick Batch 桌面整合方案.md`

## Global Constraints

- 用户可以自由选择试跑或批量，工具不强制代表图、扩批、人工美术验收或入库流程。
- 模型选项来自网关；网关能力结果分为支持、冲突、网关未声明。
- 并发由程序自适应：首轮最多 2 路；连续 8 个成功请求增加 1 路；429 停止派发、在途收尾、并发减半并按 Retry-After 冷却。
- IoU 技术门槛为未舍入值 `>= 0.86`；先按主体对齐，再一次等比采样回原画布。
- 资源目录在首次实际写入时创建；没有恢复稿时不创建恢复目录。
- 原图库、候选快照、请求历史和未登记文件不可清理；清理与写入共用锁。
- 所有面向用户的新增文案使用简洁中文；Git 新提交使用中文提交信息。

---

### Task 1: 批次领域模型和资源登记

**Files:**
- Create: `skills/batch-image/scripts/batch_image/workbench.py`
- Create: `tests/test_workbench.py`

**Interfaces:**
- `create_candidate_snapshot(source_dir: Path, selected: list[dict], preset: dict, batch_dir: Path) -> dict`
- `load_candidate_snapshot(batch_dir: Path) -> dict`
- `create_run_snapshot(batch_dir: Path, selected_ids: list[str], model: str, background: str, scheduler: dict) -> dict`
- `record_artifact(batch_dir: Path, kind: str, path: Path, source: dict) -> dict`
- `scan_resources(workspace: Path) -> dict`
- `delete_registered_artifacts(workspace: Path, selections: list[dict]) -> dict`

- [ ] **Step 1: Write failing tests** for frozen source hashes, named preset values without concurrency, run snapshots, lazy artifact directories, resource size aggregation, refusal to delete source files, and skip-on-replaced-file deletion.
- [ ] **Step 2: Run** `python -B -m unittest tests.test_workbench -v`; expect missing module/function failures.
- [ ] **Step 3: Implement** JSON snapshots with canonical serialization, SHA-256 source identity, safe relative artifact paths, atomic writes, and a per-workspace lock. Create `raw/`, `restore/`, `compare/`, or `exports/` only inside the first write operation.
- [ ] **Step 4: Run** the focused test and the existing suite `python -B -m unittest discover -s tests -v`.
- [ ] **Step 5: Commit** `git add skills/batch-image/scripts/batch_image/workbench.py tests/test_workbench.py && git commit -m "新增桌面批次与资源模型"`.

### Task 2: PySide6 shell and Linear-style navigation

**Files:**
- Create: `skills/batch-image/scripts/workbench_app.py`
- Create: `skills/batch-image/scripts/workbench_ui.py`
- Modify: `skills/batch-image/scripts/export_ui.pyw`
- Create: `tests/test_workbench_ui.py`

**Interfaces:**
- `WorkbenchWindow` owns a `QStackedWidget` with pages `prepare`, `submit`, `restore`, `export`, `resources`.
- `WorkbenchWindow.set_page(name: str) -> None` changes the visible page and breadcrumb.
- `WorkbenchWindow.closeEvent` stops accepting new work and waits for background tasks.

- [ ] **Step 1: Write failing headless Qt tests** for five page names, page switching, current breadcrumb, and no network work during page construction.
- [ ] **Step 2: Run** `python -B -m unittest tests.test_workbench_ui -v`; expect PySide6/module failures if the dependency is absent.
- [ ] **Step 3: Add** the PySide6 dependency, a dark Linear-style palette, compact sidebar, breadcrumb header, and page classes. Keep blocking work out of the GUI thread.
- [ ] **Step 4: Run** focused UI tests and existing export tests; record whether the current environment needs PySide6 installation before continuing.
- [ ] **Step 5: Commit** `git add skills/batch-image/scripts/workbench_app.py skills/batch-image/scripts/workbench_ui.py skills/batch-image/scripts/export_ui.pyw tests/test_workbench_ui.py requirements.txt && git commit -m "新增桌面工作台窗口框架"`.

### Task 3: Prepare page, presets, and candidate freeze

**Files:**
- Create: `skills/batch-image/scripts/batch_image/catalog_workspace.py`
- Modify: `skills/batch-image/scripts/workbench_ui.py`
- Modify: `skills/batch-image/scripts/workbench_app.py`
- Create: `tests/test_prepare_page.py`

- [ ] **Step 1: Write failing tests** for directory selection, numbered/mixed filename grouping, named preset save/edit/copy, per-task prompt override, freeze without network, and source change rejection before send.
- [ ] **Step 2: Run** the focused tests and verify they fail for missing prepare APIs.
- [ ] **Step 3: Implement** source discovery, thumbnail model, preset catalog that excludes concurrency/model, prompt preview, and immutable candidate snapshot creation.
- [ ] **Step 4: Run** focused and full tests.
- [ ] **Step 5: Commit** `git add ... && git commit -m "实现批次准备与候选冻结"`.

### Task 4: Gateway capability discovery and adaptive submission

**Files:**
- Create: `skills/batch-image/scripts/batch_image/capabilities.py`
- Modify: `skills/batch-image/scripts/batch_image/runner.py`
- Modify: `skills/batch-image/scripts/batch.py`
- Modify: `skills/batch-image/scripts/workbench_ui.py`
- Create: `tests/test_capabilities.py`
- Create: `tests/test_scheduler_policy.py`

- [ ] **Step 1: Write failing tests** for gateway model list parsing, supported/conflict/unknown parameter states, transparent-background test binding, 2-route startup, +1 after 8 successes, 429 stop-and-halve, Retry-After fallback, manual pause, and uncertain non-retry.
- [ ] **Step 2: Run** focused tests and verify expected failures.
- [ ] **Step 3: Implement** capability adapter with an explicit gateway interface, test-run records bound to endpoint/model/parameters, scheduler stop event, adaptive concurrency, cooldown, and a thread-safe event stream for the GUI.
- [ ] **Step 4: Run** focused/full tests with a local simulated gateway; do not call a real gateway.
- [ ] **Step 5: Commit** `git add ... && git commit -m "实现网关能力检查与自适应提交"`.

### Task 5: Restore, IoU 0.86, and on-demand comparison

**Files:**
- Create: `skills/batch-image/scripts/batch_image/restore.py`
- Create: `skills/batch-image/scripts/batch_image/compare.py`
- Modify: `skills/batch-image/scripts/workbench_ui.py`
- Create: `tests/test_restore.py`

- [ ] **Step 1: Write failing tests** for whole-run default selection, source/output hash pairing, one-pass proportional restore, lazy restore directory, true transparency, IoU values below/equal/above 0.86, and multi-selection comparison output.
- [ ] **Step 2: Run** focused tests and confirm failures.
- [ ] **Step 3: Implement** restore from raw output to original canvas, raw/model RGB and Alpha preservation, technical report rows, `technical_pass = raw_iou >= 0.86`, and comparison generation only for explicitly selected files.
- [ ] **Step 4: Run** focused/full tests; verify no restore/compare directory appears without a successful write.
- [ ] **Step 5: Commit** `git add ... && git commit -m "实现批量恢复与技术核验"`.

### Task 6: Resource management and export integration

**Files:**
- Modify: `skills/batch-image/scripts/batch_image/export.py`
- Modify: `skills/batch-image/scripts/workbench_ui.py`
- Modify: `skills/batch-image/scripts/batch.py`
- Create: `tests/test_resources.py`

- [ ] **Step 1: Write failing tests** for raw/restore/export size totals, registered external export files, selected delete, one-click cleanup, busy-file refusal, symlink/path escape refusal, and preserving unregistered files.
- [ ] **Step 2: Run** focused tests and verify expected failures.
- [ ] **Step 3: Implement** resource page grouping by batch/run/artifact kind, safe confirmation preview, deletion revalidation, export registration, and missing-artifact marking without changing request state.
- [ ] **Step 4: Run** focused/full tests.
- [ ] **Step 5: Commit** `git add ... && git commit -m "新增资源统计与清理功能"`.

### Task 7: Packaging and end-to-end verification

**Files:**
- Modify: `skills/batch-image/scripts/export_ui.pyw`
- Modify: `.github/workflows/release.yml`
- Modify: `docs/build-export-ui.md`
- Create: `tests/test_workbench_e2e.py`

- [ ] **Step 1: Write failing integration checks** for prepare → freeze → simulated submit → pause/resume → restore → export → resource scan/cleanup.
- [ ] **Step 2: Run** the integration checks and verify missing shell/packaging wiring.
- [ ] **Step 3: Implement** the new EXE entry point, PyInstaller hidden imports/data, and a smoke command that opens the five pages without network access.
- [ ] **Step 4: Run** `python -B -m unittest discover -s tests -v`, the isolated packaging checks, and a local PyInstaller build if PySide6 is available. Report unavailable GUI/build checks without claiming them passed.
- [ ] **Step 5: Commit** `git add ... && git commit -m "完成桌面工作台打包与验收"`.

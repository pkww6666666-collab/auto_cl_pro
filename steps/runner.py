"""单组强隔离状态机总控：事务水位线守护、实时进度与 ETA、弹窗现场截屏、无损恢复。"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from playwright.sync_api import Page

from config import AppSettings, LOGS_DIR, SCREENSHOTS_DIR
from dom_engine import cleanup_all_overlays, read_main_page_snapshot
from grouper import PairedGroup
from reporters import ColorLogger, ReportHub, format_duration, sanitize_filename
from steps.common import (
    BatchStats,
    StepBusinessFailure,
    try_click_reuse_config_modal,
    try_click_strategy_confirm_modal,
)
from steps.step_accounts import step2_select_accounts
from steps.step_drama import step5_sync_and_select_drama
from steps.step_materials import step1_clear_previous_materials, step3_select_materials
from steps.step_preview_submit import step6_preview_and_verify, step7_submit_and_background
from steps.step_strategy_cw import step0_check_strategy_and_copywriting, step4_ensure_copywriting_and_shuffle


class ClBatchRunner:
    """创量快手批量建计划极速状态机总控器。"""

    def __init__(
        self,
        page: Page,
        mode: str,
        run_ts: str,
        settings: Optional[AppSettings] = None,
        total_planned: int = 0,
        logs_dir: Path = LOGS_DIR,
        screenshots_dir: Path = SCREENSHOTS_DIR,
    ) -> None:
        if mode not in ("dry-run", "live"):
            raise ValueError(f"不支持的执行模式: {mode}")
        self.page = page
        self.mode = mode
        self.settings = settings or AppSettings()
        self.total_planned = total_planned
        self.reports = ReportHub(logs_dir=logs_dir, screenshots_dir=screenshots_dir, run_ts=run_ts)
        self.stats = BatchStats()
        self._state: dict = {"cw_reset_done": False}

    def close(self) -> None:
        self.reports.close()

    def _take_screenshot(self, group: PairedGroup, step_tag: str) -> str:
        safe_drama = sanitize_filename(group.drama_name, max_len=32)
        safe_step = sanitize_filename(step_tag, max_len=24)
        fname = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_G{group.group_index:03d}_{safe_drama}_{safe_step}.png"
        out_path = self.reports.screenshots_dir / fname
        try:
            self.page.screenshot(path=str(out_path), full_page=True)
            return str(out_path)
        except Exception as exc:
            ColorLogger.warn(f"截屏失败: {exc}")
            return ""

    def _progress_label(self) -> str:
        done = self.stats.total_attempted
        total = max(self.total_planned, done)
        eta_str = ""
        if done > 0 and total > done:
            eta_sec = self.stats.avg_sec_per_group * (total - done)
            eta_str = f" | 均耗时:{self.stats.avg_sec_per_group:.1f}s | 预计剩余:{format_duration(eta_sec)}"
        return f"进度 {done + 1}/{total} | 成功:{self.stats.success_count} 跳过:{self.stats.failed_count}{eta_str}"

    def run_group(self, group: PairedGroup) -> None:
        start_ts = time.monotonic()
        submit_confirmed = False
        current_step = "步骤0-初始化轻检"
        selected_materials: list[str] = []
        matched_drama_version = ""

        ColorLogger.banner(
            f"[{self._progress_label()}]\n  第 {group.group_index} 组 | 剧名: {group.drama_name} | 账户: {group.account_ids_joined}"
        )
        self.stats.total_attempted += 1

        try:
            # 非阻塞快速检查是否存在遗留确认框，无弹窗时 0 延迟
            try_click_strategy_confirm_modal(self.page)
            try_click_reuse_config_modal(self.page)
            cleanup_all_overlays(self.page)

            # 单次 CDP 快照读取主页面全部基础状态
            snapshot = read_main_page_snapshot(self.page)

            # 步骤 0：策略组与文案预检
            current_step = "步骤0-策略组与文案预检"
            step0_check_strategy_and_copywriting(self.page, self.settings, snapshot, self._state)

            # 步骤 1：清空上一轮素材残留
            current_step = "步骤1-清空素材残留"
            step1_clear_previous_materials(self.page, snapshot)

            # 步骤 2：切换媒体账户
            current_step = "步骤2-选账户"
            step2_select_accounts(self.page, group, self.settings)

            # 步骤 3：选取未使用同源素材（最多 max_materials_per_group 组×1 视频）
            current_step = "步骤3-选素材"
            selected_materials, selected_stems, matched_unused_total = step3_select_materials(
                self.page, group, self.settings
            )

            # 步骤 4：文案池兜底检查与乱序
            current_step = "步骤4-文案池与乱序"
            step4_ensure_copywriting_and_shuffle(self.page, self.settings)

            # 步骤 5：严格先同步短剧一次并选择 1-1（兜底 -1）剧集
            current_step = "步骤5-同步短剧"
            matched_drama_version = step5_sync_and_select_drama(self.page, group, self.settings)

            # 步骤 6：显式点击预览与三方防串剧硬校验
            current_step = "步骤6-预览校验"
            step6_preview_and_verify(self.page, group, selected_stems, self.settings)

            # 步骤 7：dry-run 截屏跳过 或 live 二次确认转后台提交
            current_step = "步骤7-提交审核"
            has_extra = matched_unused_total > self.settings.max_materials_per_group
            if self.mode == "dry-run":
                shot = self._take_screenshot(group, "dry_run_pass")
                elapsed = round(time.monotonic() - start_ts, 2)
                self.stats.success_count += 1
                self.stats.total_elapsed_sec += elapsed
                try:
                    self.reports.record_success(
                        group.group_index, group.drama_name, group.account_ids_joined,
                        selected_materials, matched_drama_version, self.mode,
                        "DRY_RUN_校验通过", elapsed, has_extra,
                    )
                except Exception as rep_exc:
                    ColorLogger.error(f"第 {group.group_index} 组写入 DRY-RUN 成功报表异常（不影响成功状态）: {rep_exc}")
                ColorLogger.success(f"第 {group.group_index} 组 DRY-RUN 校验通过（耗时 {elapsed}s），截图: {shot}")
            else:
                def _mark_confirmed() -> None:
                    nonlocal submit_confirmed
                    submit_confirmed = True

                step7_submit_and_background(self.page, self.settings, on_submit_confirmed=_mark_confirmed)
                elapsed = round(time.monotonic() - start_ts, 2)
                self.stats.success_count += 1
                self.stats.total_elapsed_sec += elapsed
                try:
                    self.reports.record_success(
                        group.group_index, group.drama_name, group.account_ids_joined,
                        selected_materials, matched_drama_version, self.mode,
                        "已转后台提交", elapsed, has_extra,
                    )
                except Exception as rep_exc:
                    ColorLogger.error(f"第 {group.group_index} 组写入成功报表异常（计划已提交，不影响成功状态）: {rep_exc}")
                ColorLogger.success(f"第 {group.group_index} 组已转后台提交（耗时 {elapsed}s）")

        except KeyboardInterrupt:
            if not submit_confirmed:
                ColorLogger.warn(
                    f"第 {group.group_index} 组在 [{current_step}] 被手动中断（尚未提交审核），"
                    f"下次续跑请使用 --start-group {group.group_index}"
                )
            else:
                ColorLogger.error(
                    f"第 {group.group_index} 组在点击提交确认后被手动中断！严禁回收账户，请人工核查创量后台，"
                    f"下次续跑请使用 --start-group {group.group_index + 1}"
                )
            raise

        except StepBusinessFailure as exc:
            # 先截屏保留弹窗现场，再无损关闭所有浮层（清理异常绝不掩盖原始错误与账户回收）
            shot = self._take_screenshot(group, exc.failed_step)
            try:
                cleanup_all_overlays(self.page)
            except Exception as clean_exc:
                ColorLogger.warn(f"清理残留浮层异常（已忽略以保护原始错误与账户回收）: {clean_exc}")
            elapsed = round(time.monotonic() - start_ts, 2)
            self.stats.total_elapsed_sec += elapsed
            self.stats.record_failure(exc.reason)

            if not submit_confirmed:
                to_reuse = exc.reusable_override if exc.reusable_override is not None else group.account_ids
                try:
                    reused = self.reports.reusable_writer.add_items(to_reuse)
                except Exception as reuse_exc:
                    reused = []
                    ColorLogger.error(f"写入可复用账户清单异常: {reuse_exc}")
                detail_text = exc.detail
                ColorLogger.warn(
                    f"第 {group.group_index} 组跳过 [{exc.failed_step}] {exc.reason} | 回收 {len(reused)} 户 | {detail_text}"
                )
            else:
                detail_text = f"已点击提交确认但后续状态未知，请人工核查创量后台任务 | {exc.detail}"
                ColorLogger.error(f"第 {group.group_index} 组提交后异常，严禁回收账户！{detail_text}")

            try:
                self.reports.record_failure(
                    group.group_index, group.drama_name, group.account_ids_joined,
                    selected_materials, matched_drama_version, self.mode,
                    exc.failed_step, exc.reason, detail_text, shot, elapsed, f"失败跳过:{exc.reason}",
                )
            except Exception as rep_exc:
                ColorLogger.error(f"第 {group.group_index} 组写入失败报表异常（不影响继续执行后续组）: {rep_exc}")

        except Exception as exc:
            shot = self._take_screenshot(group, current_step)
            try:
                cleanup_all_overlays(self.page)
            except Exception as clean_exc:
                ColorLogger.warn(f"清理残留浮层异常（已忽略以保护原始错误与账户回收）: {clean_exc}")
            elapsed = round(time.monotonic() - start_ts, 2)
            self.stats.total_elapsed_sec += elapsed
            reason = f"未预期异常({type(exc).__name__})"
            self.stats.record_failure(reason)

            if not submit_confirmed:
                try:
                    reused = self.reports.reusable_writer.add_items(group.account_ids)
                except Exception as reuse_exc:
                    reused = []
                    ColorLogger.error(f"写入可复用账户清单异常: {reuse_exc}")
                detail_text = str(exc)
                ColorLogger.error(
                    f"第 {group.group_index} 组在 [{current_step}] 发生异常: {exc} | 已回收 {len(reused)} 户"
                )
            else:
                detail_text = f"已点击提交确认但后续状态未知，请人工核查创量后台任务 | {exc}"
                ColorLogger.error(f"第 {group.group_index} 组在提交确认后发生异常（绝不回收账户）: {exc}")

            try:
                self.reports.record_failure(
                    group.group_index, group.drama_name, group.account_ids_joined,
                    selected_materials, matched_drama_version, self.mode,
                    current_step, reason, detail_text, shot, elapsed, f"异常跳过:{type(exc).__name__}",
                )
            except Exception as rep_exc:
                ColorLogger.error(f"第 {group.group_index} 组写入异常报表失败（不影响继续执行后续组）: {rep_exc}")

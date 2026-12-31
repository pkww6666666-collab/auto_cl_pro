"""创量广告后台（快手程序化批量创建页）极速模块化通用版 CLI 入口 (`auto_cl_pro`)。"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

from playwright.sync_api import Browser, Page, sync_playwright

from config import (
    AppSettings,
    DEFAULT_ACCOUNTS_FILE,
    DEFAULT_CDP_URL,
    DEFAULT_DRAMAS_FILE,
    DEFAULT_SETTINGS_FILE,
    LOGS_DIR,
    SettingsValidationError,
    TARGET_URL_PREFIX,
    load_settings,
)
from grouper import (
    InputValidationError,
    PairedGroup,
    load_paired_csv,
    pair_accounts_and_dramas,
    print_pairing_summary,
)
from reporters import ColorLogger, format_duration, resolve_unique_run_ts, ts_tag
from steps import ClBatchRunner


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="auto_cl_pro",
        description="创量快手批量建计划极速模块化通用版（CDP 接管模式）",
    )
    parser.add_argument("--accounts", type=Path, default=DEFAULT_ACCOUNTS_FILE, help="账户 ID 文件路径")
    parser.add_argument("--dramas", type=Path, default=DEFAULT_DRAMAS_FILE, help="剧名文件路径")
    parser.add_argument("--paired", type=Path, default=None, help="直接加载已有配对表 CSV（续跑/补跑）")
    parser.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS_FILE, help="动态业务配置文件路径")

    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument("--pair-only", action="store_true", help="仅配对生成清单并退出")
    mode_group.add_argument("--dry-run", action="store_true", help="演练模式（跑到预览三方校验通过后截屏，不提交）")
    mode_group.add_argument("--live", action="store_true", help="正式模式（提交审核并转后台提交）")

    parser.add_argument("--yes", action="store_true", help="跳过终端 y 确认直接开跑")
    parser.add_argument("--start-group", type=int, default=1, help="从指定组号开始续跑（默认 1）")
    parser.add_argument("--end-group", type=int, default=None, help="执行到指定组号为止（含，默认跑至末尾）")
    parser.add_argument(
        "--force-resubmit",
        action="store_true",
        help="允许 --paired 续跑模式下重提历史上已记录为已转后台提交的组",
    )
    parser.add_argument("--cdp", type=str, default=DEFAULT_CDP_URL, help=f"Chrome CDP 地址（默认 {DEFAULT_CDP_URL}）")
    return parser


def _load_submitted_live_history(logs_dir: Path) -> dict[tuple[str, str], str]:
    """扫描 logs/run_log_*.csv，返回历史上 live 模式已转后台提交的 (account_ids, drama_name) 记录。"""
    submitted: dict[tuple[str, str], str] = {}
    if not logs_dir.exists():
        return submitted
    for csv_path in sorted(logs_dir.glob("run_log_*.csv")):
        try:
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as fp:
                for row in csv.DictReader(fp):
                    if (row.get("mode") or "").strip() != "live":
                        continue
                    if (row.get("status") or "").strip() != "已转后台提交":
                        continue
                    acc_ids = (row.get("account_ids") or "").strip()
                    drama = (row.get("drama_name") or "").strip()
                    ts_val = (row.get("timestamp") or "").strip()
                    if acc_ids and drama:
                        submitted[(acc_ids, drama)] = f"{csv_path.name} @ {ts_val}"
        except Exception:
            continue
    return submitted


def print_settings_summary(settings: AppSettings) -> None:
    ColorLogger.banner("当前动态配置摘要 (auto_cl_pro)")
    ColorLogger.info(f"配置文件        : {settings.source_path}")
    ColorLogger.info(f"选择策略组      : {settings.strategy_group or '（沿用页面当前）'}")
    ColorLogger.info(f"目标 ROI 校验   : {settings.roi_target if settings.roi_target is not None else '（不强制校验）'}")
    ColorLogger.info(f"目标付费模式    : {settings.pay_mode or '（沿用页面默认）'}")
    ColorLogger.info(f"素材目录        : {', '.join(settings.material_dirs) if settings.material_dirs else '全部'}")
    ColorLogger.info(
        f"素材上传时间    : {settings.resolve_upload_start() or '（页面默认）'} 至 {settings.resolve_upload_end() or '（页面默认）'}"
    )
    ColorLogger.info(f"素材使用情况    : {settings.usage_status}")
    ColorLogger.info(
        f"文案分类        : {settings.copywriting_category or '所有分类'}"
        f"（首组清旧重选={'是' if settings.copywriting_reset_on_batch_start else '否'}，"
        f"勾选={settings.copywriting_select_count}条，组内上限={settings.copywriting_group_limit}）"
    )
    ColorLogger.info(
        f"短剧同步与匹配  : 搜索={settings.drama_search_type} | 同步={settings.drama_sync_mode}（每次必同步）"
        f" | 优先版本关键词={settings.drama_version_keyword or '（无）'}"
    )
    ColorLogger.info(
        f"分组与素材规则  : 每组 {settings.accounts_per_group} 户 / 单组最多 {settings.max_materials_per_group} 条素材"
    )


def locate_target_page(browser: Browser) -> Page:
    for ctx in browser.contexts:
        for pg in ctx.pages:
            if pg.url.startswith(TARGET_URL_PREFIX):
                pg.bring_to_front()
                return pg
    urls = [pg.url for ctx in browser.contexts for pg in ctx.pages]
    raise RuntimeError(f"未在当前浏览器中找到前缀为 {TARGET_URL_PREFIX!r} 的标签页！当前打开页面: {urls}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.start_group < 1:
        ColorLogger.error(f"--start-group 必须 >= 1，当前: {args.start_group}")
        return 1
    if args.end_group is not None and args.end_group < args.start_group:
        ColorLogger.error(f"--end-group ({args.end_group}) 不能小于 --start-group ({args.start_group})")
        return 1
    run_ts = resolve_unique_run_ts(LOGS_DIR, ts_tag())

    try:
        settings = load_settings(args.settings)
        print_settings_summary(settings)
    except (FileNotFoundError, SettingsValidationError, UnicodeDecodeError) as exc:
        ColorLogger.error(f"加载配置文件失败: {exc}")
        return 1

    paired_csv_path: Path | None = None
    unassigned_txt_path: Path | None = None
    try:
        if args.paired is not None:
            groups = load_paired_csv(args.paired, accounts_per_group=settings.accounts_per_group)
            paired_csv_path = args.paired
            ColorLogger.banner("已加载现有配对表")
            ColorLogger.info(f"配对表路径: {args.paired}")
            ColorLogger.success(f"共加载 {len(groups)} 组任务")
        else:
            result = pair_accounts_and_dramas(
                accounts_path=args.accounts,
                dramas_path=args.dramas,
                timestamp=run_ts,
                logs_dir=LOGS_DIR,
                accounts_per_group=settings.accounts_per_group,
            )
            print_pairing_summary(result, accounts_per_group=settings.accounts_per_group)
            groups = result.groups
            paired_csv_path = result.paired_csv_path
            unassigned_txt_path = result.unassigned_txt_path
    except (FileNotFoundError, InputValidationError, UnicodeDecodeError) as exc:
        ColorLogger.error(str(exc))
        return 1

    if args.pair_only:
        ColorLogger.success("--pair-only 模式执行完毕，已退出。")
        return 0

    pending_groups: list[PairedGroup] = [
        g
        for g in groups
        if g.group_index >= args.start_group and (args.end_group is None or g.group_index <= args.end_group)
    ]
    if not pending_groups:
        ColorLogger.warn(
            f"过滤 --start-group {args.start_group}"
            + (f" ~ --end-group {args.end_group}" if args.end_group is not None else "")
            + " 后无可执行组，退出。"
        )
        return 0

    mode = "dry-run" if args.dry_run else "live"

    # 防重复提交检查：--paired 续跑模式下自动跳过历史已提交组（可用 --force-resubmit 放行）；现场新配对仅强告警不跳过
    if mode == "live":
        submitted_history = _load_submitted_live_history(LOGS_DIR)
        if submitted_history:
            dup_hits = [
                (g, submitted_history[(g.account_ids_joined, g.drama_name)])
                for g in pending_groups
                if (g.account_ids_joined, g.drama_name) in submitted_history
            ]
            if dup_hits:
                if args.paired is not None and not args.force_resubmit:
                    ColorLogger.warn(
                        f"检测到 {len(dup_hits)} 组在历史 run_log 中已成功提交审核，--paired 续跑模式将自动跳过（如需强行重提请加 --force-resubmit）："
                    )
                    for g, ref in dup_hits:
                        ColorLogger.warn(f"  [自动跳过] 组 {g.group_index:02d} 《{g.drama_name}》 ({g.account_ids_joined}) ← {ref}")
                    skip_indices = {g.group_index for g, _ in dup_hits}
                    pending_groups = [g for g in pending_groups if g.group_index not in skip_indices]
                    if not pending_groups:
                        ColorLogger.warn("过滤历史已提交组后无剩余可执行组，退出。")
                        return 0
                else:
                    tip = "（已开启 --force-resubmit，将照常执行）" if args.force_resubmit else "（现场新配对模式仅告警不自动跳过，请人工核对是否合法重跑）"
                    ColorLogger.warn(f"强告警：以下 {len(dup_hits)} 组在历史 run_log 中已有 live 提交记录 {tip}：")
                    for g, ref in dup_hits:
                        ColorLogger.warn(f"  [历史已提交] 组 {g.group_index:02d} 《{g.drama_name}》 ({g.account_ids_joined}) ← {ref}")
    ColorLogger.info(
        f"即将以 [{mode.upper()}] 模式执行 {len(pending_groups)} 组任务"
        f"（组号: {pending_groups[0].group_index} ~ {pending_groups[-1].group_index}）"
    )
    for g in pending_groups[:5]:
        ColorLogger.info(f"  组 {g.group_index:02d}: 《{g.drama_name}》 <- {g.account_ids_joined}")
    if len(pending_groups) > 5:
        ColorLogger.info(f"  ... 共 {len(pending_groups)} 组")

    if not args.yes:
        ans = input("\n请核对以上配置与配对摘要，输入 y 确认开始操作浏览器（其他任意键取消）: ").strip().lower()
        if ans != "y":
            ColorLogger.warn("用户取消执行。")
            return 0

    ColorLogger.info(f"正在通过 CDP 接管浏览器: {args.cdp}")
    runner: ClBatchRunner | None = None
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.connect_over_cdp(args.cdp)
            except Exception as cdp_exc:
                ColorLogger.error(
                    f"无法连接到调试浏览器 ({args.cdp}): {cdp_exc}\n"
                    "  请先双击运行 `2_启动调试Chrome.bat`，登录创量并停留在快手批量创建页后再重试。"
                )
                return 1
            page = locate_target_page(browser)
            ColorLogger.success(f"已接管创量页面: {page.url}")

            runner = ClBatchRunner(
                page=page,
                mode=mode,
                run_ts=run_ts,
                settings=settings,
                total_planned=len(pending_groups),
            )
            try:
                for grp in pending_groups:
                    runner.run_group(grp)
            finally:
                runner.close()
                # 安全断开原则：严禁调用 page.close() 或 context.close()
    except KeyboardInterrupt:
        ColorLogger.warn("检测到 Ctrl+C 手动中断，已安全断开 CDP 会话（未关闭浏览器标签页）。")
    except Exception as exc:
        ColorLogger.error(f"运行中断: {exc}")
        return 1

    if runner is not None:
        ColorLogger.banner("批次执行汇总报告")
        ColorLogger.info(f"运行模式        : {mode}")
        ColorLogger.info(f"计划/尝试组数   : {len(pending_groups)} / {runner.stats.total_attempted}")
        ColorLogger.success(f"成功组数        : {runner.stats.success_count}")
        if runner.stats.failed_count > 0:
            ColorLogger.error(f"失败跳过组数    : {runner.stats.failed_count}")
            for reason, cnt in sorted(runner.stats.failure_reasons.items(), key=lambda x: -x[1]):
                ColorLogger.warn(f"  - {reason}: {cnt} 组")
        else:
            ColorLogger.info("失败跳过组数    : 0")
        ColorLogger.info(
            f"总耗时 / 均耗时 : {format_duration(runner.stats.total_elapsed_sec)} / {runner.stats.avg_sec_per_group:.1f}秒/组"
        )
        ColorLogger.info(f"回收可复用账户  : {runner.reports.reusable_writer.count} 个")
        ColorLogger.info(f"素材>3个的剧    : {runner.reports.extra_dramas_writer.count} 部")
        ColorLogger.info("输出文件清单:")
        if paired_csv_path:
            ColorLogger.info(f"  - 配对清单      : {paired_csv_path}")
        if unassigned_txt_path:
            ColorLogger.info(f"  - 未分配清单    : {unassigned_txt_path}")
        ColorLogger.info(f"  - 全量执行流水  : {runner.reports.run_log_path}")
        ColorLogger.info(f"  - 创建失败名单  : {runner.reports.failed_list_path}")
        ColorLogger.info(f"  - 可复用账户    : {runner.reports.reusable_path}")
        ColorLogger.info(f"  - 素材>3剧清单  : {runner.reports.extra_dramas_path}")
        ColorLogger.info(f"  - 成功报表Excel : {runner.reports.success_xlsx_path}")
        ColorLogger.info(f"  - 失败报表Excel : {runner.reports.failed_xlsx_path}")
        ColorLogger.info(f"  - 素材>3 Excel  : {runner.reports.extra_material_xlsx_path}")
        ColorLogger.info(f"  - 截屏目录      : {runner.reports.screenshots_dir}")

    return 0


if __name__ == "__main__":
    sys.exit(main())

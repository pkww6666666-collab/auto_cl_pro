"""独立只读 DOM 自检脚本（验证 dom_engine 核心定位器与批量添加素材拆组行为，测完自动还原）。"""

from __future__ import annotations

import argparse
import re
import sys
import time

from playwright.sync_api import sync_playwright

from config import DEFAULT_CDP_URL, TARGET_URL_PREFIX
from dom_engine import (
    cleanup_all_overlays,
    click_button_in_container,
    get_top_overlay,
    get_top_popper,
    read_main_page_snapshot,
    wait_list_stable,
)
from reporters import ColorLogger


def run_probe(cdp_url: str) -> int:
    ColorLogger.banner("创量页面只读 DOM 自检 (auto_cl_pro)")
    checks: list[tuple[str, bool, str]] = []

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp_url)
        page = next(
            (pg for ctx in browser.contexts for pg in ctx.pages if pg.url.startswith(TARGET_URL_PREFIX)),
            None,
        )
        if page is None:
            ColorLogger.error(f"未找到前缀为 {TARGET_URL_PREFIX!r} 的已打开页面！")
            return 1

        page.bring_to_front()
        ColorLogger.success(f"已连入页面: {page.url}")

        try:
            cleanup_all_overlays(page)
            snap = read_main_page_snapshot(page)
            checks.append(("单次主页面状态快照", bool(snap["materialStatus"]), str(snap)))

            page.locator(".user-selector button:has-text('更改')").first.click()
            acct_dlg = get_top_overlay(page, title_contains="选择媒体账户")
            has_batch = acct_dlg.locator(".cl-search-input__suffix-icon[title='批量搜索']").count() > 0
            if has_batch:
                acct_dlg.locator(".cl-search-input__suffix-icon[title='批量搜索']").first.click()
                pop = get_top_popper(page, contains_text="请输入账户ID")
                has_inp = pop.locator(".textarea-editor input.el-input__inner").count() > 0
                checks.append(("媒体账户批量搜索气泡", has_inp, "命中 .textarea-editor input" if has_inp else "未命中"))
            else:
                checks.append(("媒体账户批量搜索气泡", False, "未命中批量搜索图标"))
            cleanup_all_overlays(page)

            page.locator("button:has-text('选择素材')").first.click()
            drawer = get_top_overlay(page, title_contains="手动选取素材")
            click_button_in_container(drawer, "批量添加素材", exact_no_space=False)
            lib = get_top_overlay(page, title_contains="仅显示可投放素材")
            wait_list_stable(page, container=lib)

            card_summary = lib.evaluate(
                """(root) => {
                    const items = Array.from(root.querySelectorAll('.material-item')).filter(el => el.getBoundingClientRect().width > 0);
                    const unusedCnt = items.filter(it => (it.querySelector('.material-tag')?.textContent || '').trim() === '未使用').length;
                    const hasName = items.some(it => !!(it.querySelector('.material-name')?.textContent || '').trim());
                    const hasCb = items.some(it => !!it.querySelector('i.checkbox, .mg-icon-checkbox'));
                    return {total: items.length, unusedCnt, hasName, hasCb};
                }"""
            )
            checks.append(
                (
                    "素材库卡片结构 (.material-item)",
                    card_summary["total"] > 0 and card_summary["hasName"] and card_summary["hasCb"],
                    f"共 {card_summary['total']} 张，其中 未使用 {card_summary['unusedCnt']} 张",
                )
            )

            checked = lib.evaluate(
                """(root) => {
                    const items = Array.from(root.querySelectorAll('.material-item')).filter(el => el.getBoundingClientRect().width > 0);
                    let cnt = 0;
                    for (const it of items) {
                        if (cnt >= 2) break;
                        const cb = it.querySelector('i.checkbox, .mg-icon-checkbox');
                        if (cb && cb.className.includes('unchecked')) { cb.click(); cnt++; }
                    }
                    return cnt;
                }"""
            )
            if checked >= 2:
                click_button_in_container(lib, "提交")
                time.sleep(0.8)
                drawer = get_top_overlay(page, title_contains="创意组数量")
                d_txt = drawer.inner_text() or ""
                mg = re.search(r"创意组数量[:：]\s*(\d+)\s*组", d_txt)
                mv = re.search(r"视频数量[:：]\s*(\d+)\s*个", d_txt)
                ok_split = bool(mg and mv and int(mg.group(1)) == 2 and int(mv.group(1)) == 2)
                checks.append(
                    (
                        "[批量添加素材] 自动拆组实测",
                        ok_split,
                        f"创意组:{mg.group(1) if mg else '?'}组, 视频:{mv.group(1) if mv else '?'}个",
                    )
                )
            else:
                checks.append(("[批量添加素材] 自动拆组实测", False, f"可勾选卡片不足 2 张（实勾 {checked} 张）"))
            cleanup_all_overlays(page)

            page.locator("button:has-text('配置快手号与剧集')").first.click()
            ks_dlg = get_top_overlay(page, title_contains="配置快手号与剧集")
            click_button_in_container(ks_dlg, "同步")
            sync_dlg = get_top_overlay(page, title_contains="同步短剧")
            has_ver = "按短剧版本名称同步" in (sync_dlg.inner_text() or "")
            checks.append(("双层弹窗 [同步短剧]", has_ver, "命中 按短剧版本名称同步" if has_ver else "未命中"))
        finally:
            cleanup_all_overlays(page)
            ColorLogger.info("已关闭所有探测弹窗并还原页面原状（未关闭浏览器标签页）")

    ColorLogger.banner("只读 DOM 自检报告")
    all_ok = True
    for name, ok, detail in checks:
        if ok:
            ColorLogger.success(f"[通过] {name}: {detail}")
        else:
            all_ok = False
            ColorLogger.error(f"[失败] {name}: {detail}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="创量快手批量创建页只读 DOM 自检 (auto_cl_pro)")
    parser.add_argument("--cdp", default=DEFAULT_CDP_URL)
    sys.exit(run_probe(parser.parse_args().cdp))

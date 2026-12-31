"""步骤 0（策略组切换与文案预检）与步骤 4（文案池初始化与乱序）。"""

from __future__ import annotations

import re
import time

from playwright.sync_api import Page

from config import AppSettings, POLL_FAST_SEC, TIMEOUT_NORMAL_MS, TIMEOUT_SHORT_MS
from dom_engine import (
    click_button_in_container,
    click_column_header_button,
    get_column_selected_text,
    get_copywriting_add_button,
    get_strategy_title_text,
    get_top_overlay,
    select_el_dropdown_option,
    wait_list_stable,
    wait_loading_done,
    wait_until,
)
from reporters import ColorLogger
from steps.common import StepBusinessFailure, try_click_strategy_confirm_modal


def step0_check_strategy_and_copywriting(
    page: Page,
    settings: AppSettings,
    snapshot: dict,
    state: dict,
) -> None:
    """基于单次主页面快照执行策略组核对/切换（含并发竞争确认框）与文案池预检。"""
    ColorLogger.step("步骤 0：检查策略组与文案池基础状态")
    target_strategy = settings.strategy_group
    cur_strategy = snapshot["strategyTitle"]

    if not target_strategy:
        ColorLogger.info(f"配置未指定策略组，沿用页面当前策略组: {cur_strategy or '（未选）'}")
    elif target_strategy not in cur_strategy:
        ColorLogger.info(f"当前策略组为 {cur_strategy!r}，切换至 {target_strategy!r}")
        page.locator("button:has-text('选择策略组')").first.click()
        dlg = get_top_overlay(page, title_contains="选择策略组")
        wait_list_stable(page, container=dlg)

        search_inp = dlg.locator("input[placeholder*='搜索策略组']").first
        if search_inp.count() > 0:
            search_inp.click()
            search_inp.fill("")
            search_inp.fill(target_strategy)
            search_inp.press("Enter")
            wait_list_stable(page, container=dlg)

        selected = dlg.evaluate(
            """(root, targetName) => {
                const rows = Array.from(root.querySelectorAll('tbody tr')).filter(tr => tr.getBoundingClientRect().width > 0);
                let row = rows.find(tr => Array.from(tr.querySelectorAll('td')).some(td => (td.textContent || '').trim() === targetName));
                if (!row) row = rows.find(tr => (tr.textContent || '').includes(targetName));
                if (!row) return false;
                const radio = row.querySelector('.el-radio, input[type="radio"]');
                if (radio) { radio.click(); return true; }
                row.click();
                return true;
            }""",
            target_strategy,
        )
        if not selected:
            raise StepBusinessFailure("步骤0-策略组", "未找到目标策略组", f"目标: {target_strategy}")

        click_button_in_container(dlg, "确定")

        # 并发竞争等待：边监测策略变更确认框（弹出即秒点确定），边等待策略组标题生效
        def _strategy_ready() -> str:
            try_click_strategy_confirm_modal(page)
            cur = get_strategy_title_text(page)
            return cur if target_strategy in cur else ""

        after_strategy = wait_until(
            _strategy_ready,
            timeout_sec=10.0,
            poll_sec=POLL_FAST_SEC,
            err_msg=f"策略组切换后未生效（目标={target_strategy}）",
        )
        wait_loading_done(page, timeout_ms=TIMEOUT_NORMAL_MS, initial_delay_sec=0.1)
        ColorLogger.success(f"策略组已生效: {after_strategy}")
    else:
        ColorLogger.info(f"策略组已就绪: {cur_strategy}")

    # 首组按 settings.ini 配置清空旧文案
    cw_status = snapshot["copywritingStatus"]
    if settings.copywriting_reset_on_batch_start and not state.get("cw_reset_done"):
        state["cw_reset_done"] = True
        if "0组" not in cw_status:
            ColorLogger.info(
                f"按配置清空旧文案（{cw_status}），以便按分类 `{settings.copywriting_category or '所有分类'}` 重选"
            )
            click_column_header_button(page, "文案", "清空")
            wait_until(
                lambda: "0组" in get_column_selected_text(page, "文案"),
                timeout_sec=TIMEOUT_SHORT_MS / 1000.0,
                err_msg="清空旧文案未归零",
            )
            cw_status = "已选：0组"

    if "0组" in cw_status and snapshot["accountCount"] > 0 and not snapshot["cwAddDisabled"]:
        init_copywriting_pool(page, settings)
    elif "0组" not in cw_status:
        ColorLogger.info(f"文案池已就绪: {cw_status}")
    else:
        ColorLogger.info("文案池待选素材解锁后于步骤 4 初始化")


def init_copywriting_pool(page: Page, settings: AppSettings) -> None:
    """【文案池初始化子流程】：文案库 / 全账户复用 / 作品广告语 / 动态分类 + [查询] / 勾选 / 上限。"""
    target_cat = settings.copywriting_category or "所有分类"
    ColorLogger.info(
        f"执行【文案池初始化】（分类={target_cat}, 期望={settings.copywriting_select_count}条, 组内上限={settings.copywriting_group_limit}）"
    )
    add_btn = get_copywriting_add_button(page)
    if add_btn.count() == 0:
        raise StepBusinessFailure("文案初始化", "未找到文案列添加按钮")
    add_btn.click()

    dlg = get_top_overlay(page, timeout_ms=TIMEOUT_NORMAL_MS)
    wait_loading_done(page, container=dlg)

    for label in ("文案库", "全账户复用", "作品广告语"):
        dlg.evaluate(
            """(root, text) => {
                const el = Array.from(root.querySelectorAll('.el-tabs__item, .el-radio, .el-radio-button, span, div')).find(e => {
                    const r = e.getBoundingClientRect();
                    return r.width > 0 && r.height > 0 && (e.textContent || '').trim() === text;
                });
                if (el && !el.classList.contains('is-active') && !el.classList.contains('is-checked')) el.click();
            }""",
            label,
        )

    cat_clicked = dlg.evaluate(
        """(root) => {
            const blocks = Array.from(root.querySelectorAll('div, label, span')).filter(
                el => el.getBoundingClientRect().width > 0 && (el.textContent || '').trim() === '分类'
            );
            for (const b of blocks) {
                const inp = b.parentElement?.querySelector('input');
                if (inp && inp.getBoundingClientRect().width > 0) { inp.click(); return true; }
            }
            const fb = Array.from(root.querySelectorAll('input')).find(
                i => i.getBoundingClientRect().width > 0 && ((i.placeholder || '').includes('分类') || (i.value || '').includes('分类'))
            );
            if (fb) { fb.click(); return true; }
            return false;
        }"""
    )
    if cat_clicked:
        time.sleep(0.2)
        try:
            select_el_dropdown_option(page, target_cat, exact=True, timeout_ms=TIMEOUT_SHORT_MS)
        except Exception:
            if target_cat != "所有分类":
                raise StepBusinessFailure("文案初始化", "未在分类下拉框中找到目标分类", f"目标分类: {target_cat!r}")
        try:
            click_button_in_container(dlg, "查询", exact_no_space=True, timeout_ms=TIMEOUT_SHORT_MS)
        except Exception:
            pass
        wait_list_stable(page, container=dlg, timeout_ms=TIMEOUT_NORMAL_MS)

    # 先设置底部创意组内文案上限
    dlg.evaluate(
        """(root, limitVal) => {
            const b = Array.from(root.querySelectorAll('*')).find(el => (el.textContent || '').includes('创意组内文案上限') && el.querySelector('input'));
            const inp = b?.querySelector('input');
            if (inp && inp.getBoundingClientRect().width > 0 && inp.value !== String(limitVal)) {
                inp.focus();
                inp.value = String(limitVal);
                inp.dispatchEvent(new Event('input', {bubbles: true}));
                inp.dispatchEvent(new Event('change', {bubbles: true}));
            }
        }""",
        settings.copywriting_group_limit,
    )
    time.sleep(0.18)

    dlg_txt = dlg.inner_text() or ""
    m_cap = re.search(r"已选[:：]\s*\d+\s*/\s*(\d+)", dlg_txt)
    desired_cnt = min(settings.copywriting_select_count, int(m_cap.group(1))) if m_cap else settings.copywriting_select_count

    checked_cnt = dlg.evaluate(
        """(root, targetCount) => {
            const rows = Array.from(root.querySelectorAll('tbody tr, .copywriting-item, .el-table__row')).filter(r => r.getBoundingClientRect().width > 0);
            let cnt = 0;
            for (const row of rows) {
                if (cnt >= targetCount) break;
                const cb = row.querySelector('.el-checkbox');
                if (cb && !cb.classList.contains('is-disabled')) {
                    if (!cb.classList.contains('is-checked')) cb.click();
                    cnt++;
                }
            }
            return cnt;
        }""",
        desired_cnt,
    )
    if checked_cnt == 0:
        raise StepBusinessFailure("文案初始化", f"分类 `{target_cat}` 下无可勾选文案")
    if checked_cnt < desired_cnt:
        ColorLogger.warn(f"分类 `{target_cat}` 当前页勾选 {checked_cnt}/{desired_cnt} 条文案")

    click_button_in_container(dlg, "确定")
    wait_until(
        lambda: "0组" not in get_column_selected_text(page, "文案"),
        timeout_sec=8.0,
        err_msg="文案池初始化后仍为 0 组",
    )
    ColorLogger.success(f"文案池初始化完成: {get_column_selected_text(page, '文案')}（分类={target_cat}）")


def step4_ensure_copywriting_and_shuffle(page: Page, settings: AppSettings) -> None:
    ColorLogger.step("步骤 4：文案池兜底检查与乱序")
    if "0组" in get_column_selected_text(page, "文案"):
        init_copywriting_pool(page, settings)
    click_column_header_button(page, "文案", "乱序")
    time.sleep(0.2)
    ColorLogger.success(f"文案池已就绪并已乱序（{get_column_selected_text(page, '文案')}）")

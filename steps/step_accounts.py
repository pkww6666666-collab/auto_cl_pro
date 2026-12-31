"""步骤 2：高速批量粘贴切换媒体账户 + `复用配置` 并发竞争等待。"""

from __future__ import annotations

import re
import time

from playwright.sync_api import Page

from config import AppSettings, POLL_FAST_SEC, TIMEOUT_NORMAL_MS
from dom_engine import (
    click_button_in_container,
    get_selected_account_count,
    get_top_overlay,
    get_top_popper,
    wait_list_stable,
    wait_loading_done,
    wait_until,
)
from grouper import PairedGroup
from reporters import ColorLogger
from steps.common import StepBusinessFailure, try_click_reuse_config_modal


def _fill_batch_accounts_fast(pop, account_ids: list[str]) -> None:
    """优先使用单次 ClipboardEvent 粘贴注入全部账户 ID，未拆分成功时自动回退逐行输入。"""
    # 先清空气泡历史内容
    pop.evaluate(
        """(root) => {
            const clr = Array.from(root.querySelectorAll('footer button, .header-operate button')).find(
                b => b.getBoundingClientRect().width > 0 && (b.textContent || '').trim() === '清空'
            );
            if (clr) clr.click();
        }"""
    )
    time.sleep(0.12)

    # 尝试单次粘贴事件（组件 placeholder 明确支持粘贴换行）
    joined = "\n".join(account_ids)
    pasted_rows = pop.evaluate(
        """(root, text) => {
            const inp = root.querySelector('.textarea-editor input.el-input__inner');
            if (!inp) return 0;
            inp.focus();
            try {
                const dt = new DataTransfer();
                dt.setData('text/plain', text);
                const evt = new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true});
                inp.dispatchEvent(evt);
            } catch (e) {
                return 0;
            }
            return root.querySelectorAll('.textarea-editor input.el-input__inner').length;
        }""",
        joined,
    )
    time.sleep(0.15)
    actual_vals = pop.evaluate(
        """(root) => Array.from(root.querySelectorAll('.textarea-editor input.el-input__inner'))
            .map(i => (i.value || '').trim()).filter(Boolean)"""
    )
    if len(actual_vals) == len(account_ids) and set(actual_vals) == set(account_ids):
        return

    # 回退：逐行填入（100% 兼容）
    pop.evaluate(
        """(root) => {
            const clr = Array.from(root.querySelectorAll('footer button, .header-operate button')).find(
                b => b.getBoundingClientRect().width > 0 && (b.textContent || '').trim() === '清空'
            );
            if (clr) clr.click();
        }"""
    )
    time.sleep(0.1)
    for idx, acc_id in enumerate(account_ids):
        row_input = pop.locator(".textarea-editor input.el-input__inner").last
        row_input.click()
        row_input.fill(acc_id)
        if idx < len(account_ids) - 1:
            row_input.press("Enter")


def step2_select_accounts(page: Page, group: PairedGroup, settings: AppSettings) -> None:
    expected_cnt = settings.accounts_per_group
    ColorLogger.step(f"步骤 2：切换 {expected_cnt} 个媒体账户 ({group.account_ids_joined})")

    page.locator(".user-selector button:has-text('更改')").first.click()
    dlg = get_top_overlay(page, title_contains="选择媒体账户")
    wait_loading_done(page, container=dlg, initial_delay_sec=0.15)

    # 若当前已选 > 0，精确点击 `清空已选`（严禁误点筛选栏的 `清空` 按钮）
    dlg_text = dlg.inner_text() or ""
    m = re.search(r"已选\s*(\d+)\s*/\s*\d+\s*个账户", dlg_text)
    if m and int(m.group(1)) > 0:
        cleared = dlg.evaluate(
            """(root) => {
                const el = Array.from(root.querySelectorAll('span.opt-link, a, span')).find(
                    e => e.getBoundingClientRect().width > 0 && (e.textContent || '').trim() === '清空已选'
                );
                if (el) { el.click(); return true; }
                return false;
            }"""
        )
        if not cleared:
            raise StepBusinessFailure("选账户", "未找到清空已选按钮")
        wait_until(
            lambda: bool(re.search(r"已选\s*0\s*/\s*\d+\s*个账户", dlg.inner_text() or "")),
            timeout_sec=4.0,
            err_msg="点击清空已选后未归零",
        )

    # 打开批量搜索气泡并快速填入账户
    dlg.locator(".cl-search-input__suffix-icon[title='批量搜索'], .cl-search-input__batch").first.click()
    pop = get_top_popper(page, contains_text="请输入账户ID")
    _fill_batch_accounts_fast(pop, group.account_ids)
    click_button_in_container(pop, "搜索")
    wait_list_stable(page, container=dlg, timeout_ms=TIMEOUT_NORMAL_MS)

    result_info = dlg.evaluate(
        """(root, expectedIds) => {
            const totalText = root.querySelector('.el-pagination__total')?.textContent?.trim() || '';
            const rows = Array.from(root.querySelectorAll('tbody tr')).filter(tr => tr.getBoundingClientRect().width > 0);
            const expectedSet = new Set(expectedIds);
            const foundIds = [];
            for (const tr of rows) {
                const nums = (tr.textContent || '').match(/\\d{5,}/g) || [];
                const hit = nums.find(n => expectedSet.has(n));
                if (hit) foundIds.push(hit);
                else if (nums.length) foundIds.push(nums[0]);
            }
            return {totalText, rowCount: rows.length, foundIds};
        }""",
        group.account_ids,
    )

    m_tot = re.search(r"共\s*(\d+)\s*条", result_info.get("totalText") or "")
    total_cnt = int(m_tot.group(1)) if m_tot else int(result_info.get("rowCount") or 0)
    found_ids: list[str] = list(dict.fromkeys(result_info.get("foundIds") or []))
    valid_found = [acc for acc in group.account_ids if acc in set(found_ids)]
    missing_ids = [acc for acc in group.account_ids if acc not in set(found_ids)]

    if total_cnt != expected_cnt or set(found_ids) != set(group.account_ids):
        raise StepBusinessFailure(
            failed_step="选账户",
            reason="账户数量不匹配",
            detail=f"期望{expected_cnt}条实际{total_cnt}条; 缺失:{missing_ids}; 有效:{valid_found}",
            reusable_override=valid_found,
        )

    # 全选并断言已选数匹配
    dlg.locator("thead th .el-checkbox").first.click()
    wait_until(
        lambda: bool(re.search(rf"已选\s*{expected_cnt}\s*/\s*\d+\s*个账户", dlg.inner_text() or "")),
        timeout_sec=4.0,
        err_msg=f"全选后已选账户数不为 {expected_cnt}",
    )

    click_button_in_container(dlg, "确定")

    # 并发竞争等待：同时监测 `复用配置` 弹窗（弹出即秒点 [复用]）与 `选择媒体账户` 关闭 + 主页面更新为已选 N 个
    def _accounts_applied() -> bool:
        try_click_reuse_config_modal(page)
        still_open = page.evaluate(
            """() => Array.from(document.querySelectorAll('.el-dialog__wrapper')).some(el => {
                const cs = getComputedStyle(el);
                return cs.display !== 'none' && el.getBoundingClientRect().width > 80 && (el.textContent || '').includes('选择媒体账户');
            })"""
        )
        if still_open:
            return False
        reuse_open = page.evaluate(
            """() => Array.from(document.querySelectorAll('.el-message-box__wrapper, .el-dialog__wrapper')).some(el => {
                const cs = getComputedStyle(el);
                return cs.display !== 'none' && el.getBoundingClientRect().width > 80 && (el.textContent || '').includes('复用配置');
            })"""
        )
        if reuse_open:
            return False
        return get_selected_account_count(page) == expected_cnt

    wait_until(
        _accounts_applied,
        timeout_sec=12.0,
        poll_sec=POLL_FAST_SEC,
        err_msg=f"等待切换 {expected_cnt} 个媒体账户生效超时",
    )
    wait_loading_done(page, timeout_ms=TIMEOUT_NORMAL_MS, initial_delay_sec=0.1)
    ColorLogger.success(f"已成功切换 {expected_cnt} 个媒体账户")

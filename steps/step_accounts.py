"""步骤 2：高速批量粘贴切换媒体账户 + `复用配置` 并发竞争等待。"""

from __future__ import annotations

import re
import time

from playwright.sync_api import Page

from config import AppSettings, POLL_FAST_SEC, TIMEOUT_NORMAL_MS
from dom_engine import (
    DomTimeoutError,
    click_button_in_container,
    get_selected_account_count,
    get_top_overlay,
    get_top_popper,
    is_overlay_open,
    wait_list_stable,
    wait_loading_done,
    wait_until,
)
from grouper import PairedGroup
from reporters import ColorLogger
from steps.common import StepBusinessFailure, try_click_reuse_config_modal


def _read_batch_popper_values(pop) -> list[str]:
    return pop.evaluate(
        """(root) => Array.from(root.querySelectorAll('.textarea-editor input.el-input__inner'))
            .map(i => (i.value || '').trim()).filter(Boolean)"""
    )


def _clear_batch_popper(pop) -> None:
    pop.evaluate(
        """(root) => {
            const clr = Array.from(root.querySelectorAll('footer button, .header-operate button')).find(
                b => b.getBoundingClientRect().width > 0 && (b.textContent || '').trim() === '清空'
            );
            if (clr) clr.click();
        }"""
    )
    time.sleep(0.12)


def _fill_batch_accounts_fast(pop, account_ids: list[str], max_retries: int = 3) -> None:
    """优先使用单次 ClipboardEvent 粘贴注入全部账户 ID，未拆分成功时回退逐行输入并强制回读校验。"""
    expected_set = set(account_ids)
    last_vals: list[str] = []

    for attempt in range(1, max_retries + 1):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/{max_retries}] 批量填入账户 ID（上次实际={len(last_vals)}/{len(account_ids)}）")

        _clear_batch_popper(pop)

        # 1. 尝试单次粘贴事件
        joined = "\n".join(account_ids)
        pop.evaluate(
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
        last_vals = _read_batch_popper_values(pop)
        if len(last_vals) == len(account_ids) and set(last_vals) == expected_set:
            return

        # 2. 回退：逐行填入并强制回读校验
        _clear_batch_popper(pop)
        for idx, acc_id in enumerate(account_ids):
            row_input = pop.locator(".textarea-editor input.el-input__inner").last
            row_input.click(timeout=2_500)
            row_input.fill(acc_id)
            if idx < len(account_ids) - 1:
                row_input.press("Enter")
                time.sleep(0.08)

        time.sleep(0.15)
        last_vals = _read_batch_popper_values(pop)
        if len(last_vals) == len(account_ids) and set(last_vals) == expected_set:
            return

    raise StepBusinessFailure(
        failed_step="选账户",
        reason="批量填入账户ID校验失败",
        detail=f"重试 {max_retries} 次后输入框内容仍不匹配（期望={len(account_ids)}户, 实际={last_vals}）",
    )


def _capture_account_table_snapshot(dlg) -> dict:
    return dlg.evaluate(
        """(root) => {
            const loading = Array.from(root.querySelectorAll('.el-loading-mask')).some(el => {
                const cs = getComputedStyle(el);
                const r = el.getBoundingClientRect();
                return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
            });
            const totalText = root.querySelector('.el-pagination__total')?.textContent?.trim() || '';
            const rows = Array.from(root.querySelectorAll('tbody tr')).filter(tr => tr.getBoundingClientRect().width > 0);
            const rowSigs = rows.map(tr => (tr.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 80));
            const txt = root.textContent || '';
            const hasEmpty = txt.includes('暂无数据');
            return {loading, totalText, rowCount: rows.length, rowSigs, hasEmpty};
        }"""
    )


def step2_select_accounts(page: Page, group: PairedGroup, settings: AppSettings) -> None:
    expected_cnt = settings.accounts_per_group
    ColorLogger.step(f"步骤 2：切换 {expected_cnt} 个媒体账户 ({group.account_ids_joined})")

    dlg = None
    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 点击 [更改] 打开选择媒体账户弹窗")
        try:
            page.locator(".user-selector button:has-text('更改')").first.click(timeout=3_000)
            dlg = get_top_overlay(page, title_contains="选择媒体账户", timeout_ms=5_000)
            break
        except Exception:
            if attempt == 3:
                raise StepBusinessFailure("选账户", "打开选择媒体账户弹窗失败", "点击更改重试 3 次未弹出")
    assert dlg is not None
    wait_loading_done(page, container=dlg, initial_delay_sec=0.15)

    # 若当前已选 > 0，精确点击 `清空已选`（严禁误点筛选栏的 `清空` 按钮），最多重试 3 次
    dlg_text = dlg.inner_text() or ""
    m = re.search(r"已选\s*(\d+)\s*/\s*\d+\s*个账户", dlg_text)
    if m and int(m.group(1)) > 0:
        cleared_ok = False
        for attempt in range(1, 4):
            if attempt > 1:
                ColorLogger.warn(f"[重试 {attempt}/3] 点击 [清空已选] 归零媒体账户")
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
                continue
            try:
                wait_until(
                    lambda: bool(re.search(r"已选\s*0\s*/\s*\d+\s*个账户", dlg.inner_text() or "")),
                    timeout_sec=3.0,
                    err_msg="点击清空已选后未归零",
                )
                cleared_ok = True
                break
            except DomTimeoutError:
                continue
        if not cleared_ok:
            raise StepBusinessFailure("选账户", "清空已选账户失败", "重试 3 次后已选账户未归零")

    # 采集搜索前基准快照，执行批量搜索并确认列表确实刷新（未确认刷新时全额回收，绝不误判无效账户）
    base_snap = _capture_account_table_snapshot(dlg)
    expected_set = set(group.account_ids)
    search_refreshed = False

    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 批量搜索媒体账户并验证列表刷新")

        pop = None
        for pop_try in range(1, 4):
            try:
                dlg.locator(".cl-search-input__suffix-icon[title='批量搜索'], .cl-search-input__batch").first.click(timeout=2_500)
                pop = get_top_popper(page, contains_text="请输入账户ID", timeout_ms=4_000)
                break
            except Exception:
                if pop_try == 3:
                    raise StepBusinessFailure("选账户", "打开批量搜索气泡失败", "重试 3 次未弹出批量搜索框")
        assert pop is not None

        _fill_batch_accounts_fast(pop, group.account_ids, max_retries=3)
        click_button_in_container(pop, "搜索", timeout_ms=3_000)

        poll_deadline = time.monotonic() + 6.0
        saw_loading = False
        empty_confirm = 0
        while time.monotonic() < poll_deadline:
            cur = _capture_account_table_snapshot(dlg)
            if cur["loading"]:
                saw_loading = True
                empty_confirm = 0
                time.sleep(0.2)
                continue

            changed = (cur["rowSigs"] != base_snap["rowSigs"]) or (cur["totalText"] != base_snap["totalText"])
            all_present = all(any(acc in sig for sig in cur["rowSigs"]) for acc in expected_set)
            is_empty = ("共 0 条" in cur["totalText"] or "共0条" in cur["totalText"] or cur["hasEmpty"])

            if cur["rowCount"] > 0 and (changed or (saw_loading and all_present) or all_present):
                search_refreshed = True
                break
            if cur["rowCount"] == 0 and is_empty and (base_snap["rowCount"] > 0 or saw_loading):
                empty_confirm += 1
                if empty_confirm >= 3:
                    search_refreshed = True
                    break
            time.sleep(0.2)

        if search_refreshed:
            wait_list_stable(page, container=dlg, timeout_ms=TIMEOUT_NORMAL_MS)
            break

    if not search_refreshed:
        raise StepBusinessFailure(
            failed_step="选账户",
            reason="账户批量搜索未生效",
            detail=f"重试 3 次后账户表格未确认刷新（期望账户={group.account_ids_joined}）",
        )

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

    if total_cnt != expected_cnt or set(found_ids) != expected_set:
        raise StepBusinessFailure(
            failed_step="选账户",
            reason="账户数量不匹配",
            detail=f"期望{expected_cnt}条实际{total_cnt}条; 缺失:{missing_ids}; 有效:{valid_found}",
            reusable_override=valid_found,
        )

    # 全选并断言已选数匹配（最多重试 3 次）
    selected_ok = False
    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 勾选表头全选复选框")
        try:
            dlg.locator("thead th .el-checkbox").first.click(timeout=2_500)
        except Exception:
            dlg.evaluate("root => root.querySelector('thead th .el-checkbox')?.click()")
        try:
            wait_until(
                lambda: bool(re.search(rf"已选\s*{expected_cnt}\s*/\s*\d+\s*个账户", dlg.inner_text() or "")),
                timeout_sec=3.0,
                err_msg=f"全选后已选账户数不为 {expected_cnt}",
            )
            selected_ok = True
            break
        except DomTimeoutError:
            continue
    if not selected_ok:
        raise StepBusinessFailure("选账户", f"全选账户失败（未达到已选 {expected_cnt} 户）")

    click_button_in_container(dlg, "确定")

    # 并发竞争等待：同时监测 `复用配置` 弹窗（弹出即秒点 [复用]）、补点被吞的 [确定]、以及主页面更新为已选 N 个
    confirm_clicks = 1
    last_confirm_ts = time.monotonic()

    def _accounts_applied() -> bool:
        nonlocal confirm_clicks, last_confirm_ts
        try_click_reuse_config_modal(page)
        still_open = is_overlay_open(page, "选择媒体账户")
        reuse_open = is_overlay_open(page, "复用配置")
        if still_open:
            if not reuse_open and confirm_clicks < 3 and (time.monotonic() - last_confirm_ts) >= 3.5:
                confirm_clicks += 1
                last_confirm_ts = time.monotonic()
                ColorLogger.warn(f"[重试 {confirm_clicks}/3] 补点选择媒体账户弹窗 [确定]")
                try:
                    cur_dlg = get_top_overlay(page, title_contains="选择媒体账户", timeout_ms=2_000)
                    click_button_in_container(cur_dlg, "确定", timeout_ms=2_000)
                except Exception:
                    pass
            return False
        if reuse_open:
            return False
        return get_selected_account_count(page) == expected_cnt

    try:
        wait_until(
            _accounts_applied,
            timeout_sec=12.0,
            poll_sec=POLL_FAST_SEC,
            err_msg=f"等待切换 {expected_cnt} 个媒体账户生效超时",
        )
    except DomTimeoutError as exc:
        raise StepBusinessFailure("选账户", "切换媒体账户未生效", str(exc)) from exc

    wait_loading_done(page, timeout_ms=TIMEOUT_NORMAL_MS, initial_delay_sec=0.1)
    ColorLogger.success(f"已成功切换 {expected_cnt} 个媒体账户")

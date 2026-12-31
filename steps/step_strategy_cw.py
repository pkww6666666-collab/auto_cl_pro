"""步骤 0（策略组切换与文案预检）与步骤 4（文案池初始化与乱序）。"""

from __future__ import annotations

import re
import time

from playwright.sync_api import Page

from config import AppSettings, POLL_FAST_SEC, TIMEOUT_NORMAL_MS, TIMEOUT_SHORT_MS
from dom_engine import (
    DomTimeoutError,
    click_button_and_wait_overlay_closed,
    click_button_in_container,
    click_column_header_button,
    get_column_selected_text,
    get_copywriting_add_button,
    get_strategy_title_text,
    get_top_overlay,
    is_overlay_open,
    select_el_dropdown_option,
    wait_list_stable,
    wait_loading_done,
    wait_until,
)
from reporters import ColorLogger
from steps.common import StepBusinessFailure, try_click_strategy_confirm_modal

_STRATEGY_PREFIX_RE = re.compile(r"^(?:当前策略组|策略组)\s*[:：]\s*")


def _match_strategy_name(actual_text: str, target_name: str) -> tuple[bool, bool]:
    """策略组匹配：精确相等优先（剥离常见前缀）；其次允许 token 边界匹配（严禁后接数字/连字符/字母/汉字后缀）。"""
    clean = _STRATEGY_PREFIX_RE.sub("", (actual_text or "").strip()).strip()
    target = (target_name or "").strip()
    if not clean or not target:
        return False, False
    if clean == target:
        return True, True
    boundary_re = re.compile(
        rf"(?<![0-9A-Za-z_\-\u4e00-\u9fff]){re.escape(target)}(?![0-9A-Za-z_\-\u4e00-\u9fff.])"
    )
    if boundary_re.search(clean):
        return True, False
    return False, False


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

    cur_matched, cur_exact = _match_strategy_name(cur_strategy, target_strategy) if target_strategy else (True, True)
    if not target_strategy:
        ColorLogger.info(f"配置未指定策略组，沿用页面当前策略组: {cur_strategy or '（未选）'}")
    elif not cur_matched:
        ColorLogger.info(f"当前策略组为 {cur_strategy!r}，切换至 {target_strategy!r}")
        dlg = None
        for attempt in range(1, 4):
            if attempt > 1:
                ColorLogger.warn(f"[重试 {attempt}/3] 点击 [选择策略组] 打开策略弹窗")
            try:
                page.locator("button:has-text('选择策略组')").first.click(timeout=3_000)
                dlg = get_top_overlay(page, title_contains="选择策略组", timeout_ms=5_000)
                break
            except Exception:
                if attempt == 3:
                    raise StepBusinessFailure("步骤0-策略组", "打开选择策略组弹窗失败", f"目标: {target_strategy}")
        assert dlg is not None
        wait_list_stable(page, container=dlg)

        search_inp = dlg.locator("input[placeholder*='搜索策略组']").first
        if search_inp.count() > 0:
            for attempt in range(1, 4):
                if attempt > 1:
                    ColorLogger.warn(f"[重试 {attempt}/3] 输入并搜索策略组: {target_strategy!r}")
                search_inp.click(timeout=2_500)
                search_inp.fill("")
                search_inp.fill(target_strategy)
                if (search_inp.input_value() or "").strip() == target_strategy:
                    search_inp.press("Enter")
                    wait_list_stable(page, container=dlg)
                    break

        # 精确相等优先（剥离 el-tag/el-badge）；其次 token 边界匹配并告警，绝不退回宽泛子串 includes
        rows_info = dlg.evaluate(
            """(root) => {
                const rows = Array.from(root.querySelectorAll('tbody tr')).filter(tr => tr.getBoundingClientRect().width > 0);
                return rows.map((tr, idx) => {
                    const cells = Array.from(tr.querySelectorAll('td')).map(td => {
                        const clone = td.cloneNode(true);
                        clone.querySelectorAll('.el-tag, .el-badge').forEach(n => n.remove());
                        return (clone.textContent || '').trim();
                    });
                    return {idx, cells};
                });
            }"""
        )

        target_row_idx: int | None = None
        matched_cell_text = ""
        matched_exact = False
        for row in rows_info:
            for c_txt in row["cells"]:
                ok, is_exact = _match_strategy_name(c_txt, target_strategy)
                if ok and is_exact:
                    target_row_idx = row["idx"]
                    matched_cell_text = c_txt
                    matched_exact = True
                    break
            if target_row_idx is not None:
                break

        if target_row_idx is None:
            for row in rows_info:
                for c_txt in row["cells"]:
                    ok, is_exact = _match_strategy_name(c_txt, target_strategy)
                    if ok and not is_exact:
                        target_row_idx = row["idx"]
                        matched_cell_text = c_txt
                        matched_exact = False
                        break
                if target_row_idx is not None:
                    break

        if target_row_idx is None:
            raise StepBusinessFailure("步骤0-策略组", "未找到目标策略组", f"目标: {target_strategy}")
        if not matched_exact:
            ColorLogger.warn(
                f"策略组精确匹配未命中，已通过 token 边界匹配命中: 单元格={matched_cell_text!r} (目标={target_strategy!r})"
            )

        radio_ok = False
        for attempt in range(1, 4):
            if attempt > 1:
                ColorLogger.warn(f"[重试 {attempt}/3] 勾选目标策略组行: {target_strategy!r}")
            radio_ok = bool(
                dlg.evaluate(
                    """(root, rowIdx) => {
                        const rows = Array.from(root.querySelectorAll('tbody tr')).filter(tr => tr.getBoundingClientRect().width > 0);
                        const row = rows[rowIdx];
                        if (!row) return false;
                        row.scrollIntoView({block: 'center'});
                        const radio = row.querySelector('.el-radio, input[type="radio"]');
                        if (radio) radio.click();
                        else row.click();
                        return true;
                    }""",
                    target_row_idx,
                )
            )
            time.sleep(0.18)
            is_checked = bool(
                dlg.evaluate(
                    """(root, rowIdx) => {
                        const rows = Array.from(root.querySelectorAll('tbody tr')).filter(tr => tr.getBoundingClientRect().width > 0);
                        const row = rows[rowIdx];
                        if (!row) return false;
                        const radio = row.querySelector('.el-radio');
                        const inp = row.querySelector('input[type="radio"]');
                        return Boolean((radio && radio.classList.contains('is-checked')) || (inp && inp.checked) || row.classList.contains('current-row'));
                    }""",
                    target_row_idx,
                )
            )
            if radio_ok and is_checked:
                break

        click_button_in_container(dlg, "确定")

        # 并发竞争等待：边监测策略变更确认框（弹出即秒点确定），边补点被吞的 [确定]，边等待策略组标题生效
        confirm_clicks = 1
        last_confirm_ts = time.monotonic()

        def _strategy_ready() -> str:
            nonlocal confirm_clicks, last_confirm_ts
            try_click_strategy_confirm_modal(page)
            if is_overlay_open(page, "选择策略组"):
                if confirm_clicks < 3 and (time.monotonic() - last_confirm_ts) >= 3.5:
                    confirm_clicks += 1
                    last_confirm_ts = time.monotonic()
                    ColorLogger.warn(f"[重试 {confirm_clicks}/3] 补点选择策略组弹窗 [确定]")
                    try:
                        cur_dlg = get_top_overlay(page, title_contains="选择策略组", timeout_ms=2_000)
                        click_button_in_container(cur_dlg, "确定", timeout_ms=2_000)
                    except Exception:
                        pass
                return ""
            cur = get_strategy_title_text(page)
            ok, _ = _match_strategy_name(cur, target_strategy)
            return cur if ok else ""

        try:
            after_strategy = wait_until(
                _strategy_ready,
                timeout_sec=12.0,
                poll_sec=POLL_FAST_SEC,
                err_msg=f"策略组切换后未生效（目标={target_strategy}）",
            )
        except DomTimeoutError as exc:
            raise StepBusinessFailure("步骤0-策略组", "策略组切换未生效", str(exc)) from exc
        wait_loading_done(page, timeout_ms=TIMEOUT_NORMAL_MS, initial_delay_sec=0.1)
        ColorLogger.success(f"策略组已生效: {after_strategy}")
    else:
        if not cur_exact:
            ColorLogger.warn(f"当前策略组按 token 边界匹配就绪: 页面={cur_strategy!r} (目标={target_strategy!r})")
        else:
            ColorLogger.info(f"策略组已就绪: {cur_strategy}")

    # 首组按 settings.ini 配置清空旧文案（重试 3 次）
    cw_status = snapshot["copywritingStatus"]
    if settings.copywriting_reset_on_batch_start and not state.get("cw_reset_done"):
        state["cw_reset_done"] = True
        if "0组" not in cw_status:
            ColorLogger.info(
                f"按配置清空旧文案（{cw_status}），以便按分类 `{settings.copywriting_category or '所有分类'}` 重选"
            )
            cleared_ok = False
            for attempt in range(1, 4):
                if attempt > 1:
                    ColorLogger.warn(f"[重试 {attempt}/3] 清空主页面旧文案")
                try:
                    click_column_header_button(page, "文案", "清空")
                    wait_until(
                        lambda: "0组" in get_column_selected_text(page, "文案"),
                        timeout_sec=3.5,
                        err_msg="清空旧文案未归零",
                    )
                    cleared_ok = True
                    break
                except DomTimeoutError:
                    continue
            if not cleared_ok:
                raise StepBusinessFailure("步骤0-文案", "清空旧文案未归零", f"重试 3 次后当前={get_column_selected_text(page, '文案')}")
            cw_status = "已选：0组"

    if "0组" in cw_status and snapshot["accountCount"] > 0 and not snapshot["cwAddDisabled"]:
        init_copywriting_pool(page, settings)
    elif "0组" not in cw_status:
        ColorLogger.info(f"文案池已就绪: {cw_status}")
    else:
        ColorLogger.info("文案池待选素材解锁后于步骤 4 初始化")


_CW_OVERLAY_KEYWORDS = ("文案", "作品广告语", "添加标题")


def _locate_copywriting_overlay(page: Page, timeout_ms: int = 5_000):
    """按优先级依次匹配文案弹窗关键词（文案 → 作品广告语 → 添加标题），最后兜底无 title 取顶层。"""
    deadline = time.monotonic() + timeout_ms / 1000.0
    fallback_after = time.monotonic() + min(2.0, timeout_ms / 1000.0 * 0.5)
    while time.monotonic() < deadline:
        for kw in _CW_OVERLAY_KEYWORDS:
            if is_overlay_open(page, kw):
                return get_top_overlay(page, title_contains=kw, timeout_ms=1_500), kw
        if time.monotonic() >= fallback_after:
            try:
                rem_ms = max(500, int((deadline - time.monotonic()) * 1000))
                dlg = get_top_overlay(page, title_contains=None, timeout_ms=rem_ms)
                txt = dlg.inner_text() or ""
                matched_kw = next((kw for kw in _CW_OVERLAY_KEYWORDS if kw in txt), "")
                return dlg, matched_kw
            except DomTimeoutError:
                break
        time.sleep(POLL_FAST_SEC)
    raise DomTimeoutError("等待文案弹窗打开超时（已依次尝试 文案/作品广告语/添加标题 及顶层兜底）")


def _read_cw_selected_count(dlg) -> tuple[int, int | None]:
    txt = dlg.inner_text() or ""
    m = re.search(r"已选[:：]\s*(\d+)\s*/\s*(\d+)", txt)
    if m:
        return int(m.group(1)), int(m.group(2))
    checked_dom = int(
        dlg.evaluate(
            "root => Array.from(root.querySelectorAll('tbody tr .el-checkbox.is-checked, .copywriting-item .el-checkbox.is-checked')).length"
        )
    )
    return checked_dom, None


def init_copywriting_pool(page: Page, settings: AppSettings) -> None:
    """【文案池初始化子流程】：文案库 / 全账户复用 / 作品广告语 / 动态分类 + [查询] / 勾选 / 上限。"""
    target_cat = settings.copywriting_category or "所有分类"
    ColorLogger.info(
        f"执行【文案池初始化】（分类={target_cat}, 期望={settings.copywriting_select_count}条, 组内上限={settings.copywriting_group_limit}）"
    )

    dlg = None
    cw_overlay_kw = ""
    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 点击文案列 [添加] 打开文案弹窗")
        add_btn = get_copywriting_add_button(page)
        if add_btn.count() == 0:
            raise StepBusinessFailure("文案初始化", "未找到文案列添加按钮")
        try:
            add_btn.click(timeout=3_000)
            dlg, cw_overlay_kw = _locate_copywriting_overlay(page, timeout_ms=5_000)
            break
        except Exception:
            if attempt == 3:
                raise StepBusinessFailure("文案初始化", "打开文案弹窗失败", "点击添加重试 3 次未弹出")
    assert dlg is not None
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
        time.sleep(0.15)
    wait_loading_done(page, container=dlg, initial_delay_sec=0.08)

    # 动态分类选择 + 回读确认（显式指定分类时绝不静默跳过）
    cat_done = False
    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 选择文案分类: {target_cat!r}")
        cat_clicked = bool(
            dlg.evaluate(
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
        )
        if not cat_clicked:
            if target_cat == "所有分类":
                cat_done = True
                break
            time.sleep(0.25)
            continue

        time.sleep(0.2)
        try:
            select_el_dropdown_option(page, target_cat, exact=True, timeout_ms=TIMEOUT_SHORT_MS)
        except Exception:
            if target_cat == "所有分类":
                cat_done = True
                break
            if attempt == 3:
                raise StepBusinessFailure("文案初始化", "未在分类下拉框中找到目标分类", f"目标分类: {target_cat!r}")
            continue

        try:
            click_button_in_container(dlg, "查询", exact_no_space=True, timeout_ms=TIMEOUT_SHORT_MS)
        except Exception:
            pass
        wait_list_stable(page, container=dlg, timeout_ms=TIMEOUT_NORMAL_MS)
        cat_done = True
        break

    if not cat_done and target_cat != "所有分类":
        raise StepBusinessFailure("文案初始化", "未找到文案分类筛选框", f"目标分类: {target_cat!r}")

    # 设置底部创意组内文案上限并回读确认（最多重试 3 次）
    target_limit = str(settings.copywriting_group_limit)
    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 设置创意组内文案上限={target_limit}")
        cur_val = dlg.evaluate(
            """(root, limitVal) => {
                const b = Array.from(root.querySelectorAll('*')).find(el => (el.textContent || '').includes('创意组内文案上限') && el.querySelector('input'));
                const inp = b?.querySelector('input');
                if (!inp || inp.getBoundingClientRect().width === 0) return null;
                if (inp.value !== String(limitVal)) {
                    inp.focus();
                    inp.value = String(limitVal);
                    inp.dispatchEvent(new Event('input', {bubbles: true}));
                    inp.dispatchEvent(new Event('change', {bubbles: true}));
                    inp.blur();
                }
                return inp.value;
            }""",
            settings.copywriting_group_limit,
        )
        if cur_val is None or str(cur_val).strip() == target_limit:
            break
        time.sleep(0.15)
    time.sleep(0.15)

    _, cap_limit = _read_cw_selected_count(dlg)
    desired_cnt = min(settings.copywriting_select_count, cap_limit) if cap_limit is not None else settings.copywriting_select_count

    # 逐行勾选文案并校验实际已选计数（最多重试 3 轮，不重复点击已勾选行）
    avail_cnt = int(
        dlg.evaluate(
            """(root) => Array.from(root.querySelectorAll('tbody tr, .copywriting-item, .el-table__row'))
                .filter(r => r.getBoundingClientRect().width > 0 && r.querySelector('.el-checkbox:not(.is-disabled)')).length"""
        )
    )
    if avail_cnt == 0:
        raise StepBusinessFailure("文案初始化", f"分类 `{target_cat}` 下无可勾选文案")
    target_select_cnt = min(desired_cnt, avail_cnt)

    actual_sel = 0
    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 补勾文案复选框（当前已选={actual_sel}/{target_select_cnt}）")
        dlg.evaluate(
            """(root, targetCount) => {
                const rows = Array.from(root.querySelectorAll('tbody tr, .copywriting-item, .el-table__row')).filter(r => r.getBoundingClientRect().width > 0);
                let checkedNow = rows.filter(r => {
                    const cb = r.querySelector('.el-checkbox');
                    return cb && cb.classList.contains('is-checked');
                }).length;
                for (const row of rows) {
                    if (checkedNow >= targetCount) break;
                    const cb = row.querySelector('.el-checkbox');
                    if (cb && !cb.classList.contains('is-disabled') && !cb.classList.contains('is-checked')) {
                        cb.click();
                        checkedNow++;
                    }
                }
            }""",
            target_select_cnt,
        )
        time.sleep(0.25)
        actual_sel, _ = _read_cw_selected_count(dlg)
        if actual_sel >= target_select_cnt:
            break

    if actual_sel == 0:
        raise StepBusinessFailure("文案初始化", f"分类 `{target_cat}` 勾选文案失败（实际已选 0 条）")
    if actual_sel < desired_cnt:
        ColorLogger.warn(f"分类 `{target_cat}` 当前页已选 {actual_sel}/{desired_cnt} 条文案")

    # 刷新关闭校验关键词（点击 tab 后弹窗文本可能更丰富）；若均未命中则回退顶层点击并校验主页面文案更新
    close_kw = cw_overlay_kw
    if not close_kw:
        close_kw = next((kw for kw in _CW_OVERLAY_KEYWORDS if is_overlay_open(page, kw)), "")

    if close_kw:
        try:
            click_button_and_wait_overlay_closed(
                page,
                overlay_title_contains=close_kw,
                btn_text="确定",
                exact_no_space=True,
                max_retries=3,
                close_timeout_ms=4_000,
                action_label=f"确定文案池并关闭文案弹窗({close_kw})",
            )
        except DomTimeoutError as exc:
            raise StepBusinessFailure("文案初始化", "文案弹窗确定后未关闭", str(exc)) from exc
    else:
        closed_ok = False
        for attempt in range(1, 4):
            if attempt > 1:
                ColorLogger.warn(f"[重试 {attempt}/3] 补点文案顶层弹窗 [确定]")
            try:
                top_dlg = get_top_overlay(page, title_contains=None, timeout_ms=2_000)
                click_button_in_container(top_dlg, "确定", exact_no_space=True, timeout_ms=2_500)
            except DomTimeoutError:
                pass
            try:
                wait_until(
                    lambda: "0组" not in get_column_selected_text(page, "文案"),
                    timeout_sec=4.0,
                    err_msg="文案池初始化后仍为 0 组",
                )
                closed_ok = True
                break
            except DomTimeoutError:
                continue
        if not closed_ok:
            raise StepBusinessFailure("文案初始化", "文案弹窗确定后未生效（主页面仍为 0 组）")

    try:
        wait_until(
            lambda: "0组" not in get_column_selected_text(page, "文案"),
            timeout_sec=8.0,
            err_msg="文案池初始化后仍为 0 组",
        )
    except DomTimeoutError as exc:
        raise StepBusinessFailure("文案初始化", "文案池初始化后仍为 0 组", str(exc)) from exc
    ColorLogger.success(f"文案池初始化完成: {get_column_selected_text(page, '文案')}（分类={target_cat}）")


def step4_ensure_copywriting_and_shuffle(page: Page, settings: AppSettings) -> None:
    ColorLogger.step("步骤 4：文案池兜底检查与乱序")
    if "0组" in get_column_selected_text(page, "文案"):
        init_copywriting_pool(page, settings)
    click_column_header_button(page, "文案", "乱序")
    time.sleep(0.2)
    ColorLogger.success(f"文案池已就绪并已乱序（{get_column_selected_text(page, '文案')}）")

"""步骤 6（自适应预览就绪 + 三方防串剧硬校验）与步骤 7（二次确认 + 高频转后台提交）。"""

from __future__ import annotations

import re
import time
from typing import Callable

from playwright.sync_api import Page

from config import (
    AppSettings,
    CONVERT_TARGET_KEYWORD,
    EXPECTED_BID_TEXT,
    POLL_FAST_SEC,
    TIMEOUT_NORMAL_MS,
    TIMEOUT_PREVIEW_MS,
    TIMEOUT_UPLOAD_MODAL_MS,
)
from dom_engine import (
    DomTimeoutError,
    click_button_in_container,
    get_top_overlay,
    is_overlay_open,
    wait_loading_done,
    wait_until,
)
from grouper import PairedGroup, is_same_drama
from reporters import ColorLogger
from steps.common import (
    StepBusinessFailure,
    parse_roi_float,
    strip_adgroup_name_suffix,
    strip_target_drama_suffix,
)


def _read_preview_rows(page: Page) -> list[list[str]]:
    return page.evaluate(
        """() => {
            const trs = Array.from(document.querySelectorAll('tbody tr')).filter(tr => {
                if (tr.closest('.config-table')) return false;
                const r = tr.getBoundingClientRect();
                if (r.width < 200 || r.height < 20) return false;
                const txt = tr.textContent || '';
                return txt.includes('ROI系数') || txt.includes('付费模式') || txt.includes('推广短剧');
            });
            return trs.map(tr => Array.from(tr.querySelectorAll('td')).map(td => (td.innerText || '').trim()));
        }"""
    )


def _has_page_loading(page: Page) -> bool:
    return bool(
        page.evaluate(
            """() => Array.from(document.querySelectorAll('.el-loading-mask')).some(el => {
                const cs = getComputedStyle(el);
                const r = el.getBoundingClientRect();
                return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
            })"""
        )
    )


def step6_preview_and_verify(
    page: Page,
    group: PairedGroup,
    selected_stems: list[str],
    settings: AppSettings,
) -> None:
    ColorLogger.step("步骤 6：显式点击 [预览广告组] 并执行三方防串剧硬校验")
    expected_acc_cnt = settings.accounts_per_group
    submit_btn = page.locator("button:has-text('全部提交审核')").first
    preview_btn = page.locator("button:has-text('预览广告组')").first

    def _read_account_tabs() -> list[dict]:
        return page.evaluate(
            """() => Array.from(document.querySelectorAll('.el-tabs__item')).filter(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && /\\d{5,}/.test(el.textContent || '');
            }).map((el, idx) => ({
                idx,
                text: (el.textContent || '').trim(),
                active: el.classList.contains('is-active'),
            }))"""
        )

    def _preview_ready() -> list[dict] | None:
        if submit_btn.count() == 0:
            return None
        ready = submit_btn.evaluate(
            "b => b.getBoundingClientRect().width > 0 && !b.disabled && !b.classList.contains('is-disabled')"
        )
        if not ready:
            return None
        tabs = _read_account_tabs()
        if len(tabs) >= expected_acc_cnt and all(any(acc in t["text"] for t in tabs) for acc in group.account_ids):
            return tabs
        return None

    # 点击 [预览广告组] 并确认触发（防首点被过渡吞掉白等 90 秒），最多重试 3 次
    before_tabs = [t["text"] for t in _read_account_tabs()]
    triggered = False
    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 补点 [预览广告组] 触发预览生成")
        try:
            preview_btn.click(timeout=3_000)
        except Exception as exc:
            ColorLogger.warn(f"第 {attempt}/3 次原生点击 [预览广告组] 异常，尝试 JS 兜底: {exc}")
            page.evaluate(
                """() => {
                    const b = Array.from(document.querySelectorAll('button')).find(
                        el => el.getBoundingClientRect().width > 0 && (el.textContent || '').includes('预览广告组')
                    );
                    if (b) b.click();
                }"""
            )

        check_deadline = time.monotonic() + 5.0
        while time.monotonic() < check_deadline:
            if _has_page_loading(page):
                triggered = True
                break
            cur_tabs = [t["text"] for t in _read_account_tabs()]
            if cur_tabs != before_tabs and len(cur_tabs) >= expected_acc_cnt:
                triggered = True
                break
            if _preview_ready() is not None and (cur_tabs != before_tabs or attempt >= 2):
                triggered = True
                break
            time.sleep(0.25)
        if triggered:
            break

    wait_loading_done(page, timeout_ms=TIMEOUT_PREVIEW_MS, initial_delay_sec=0.1)
    try:
        tabs = wait_until(
            _preview_ready,
            timeout_sec=TIMEOUT_PREVIEW_MS / 1000.0,
            poll_sec=0.3,
            err_msg="等待预览广告组就绪及全部账户标签页超时",
        )
    except DomTimeoutError as exc:
        raise StepBusinessFailure("预览校验", "预览广告组超时未就绪", str(exc)) from exc
    _ = tabs
    time.sleep(0.35)

    ver_kw = settings.drama_version_keyword
    total_rows = 0
    saw_any_target_drama = False

    for acc_id in group.account_ids:
        # 切换账户标签页（若激活失败最多重试 3 次）
        activated = False
        for tab_attempt in range(1, 4):
            if tab_attempt > 1:
                ColorLogger.warn(f"[重试 {tab_attempt}/3] 切换预览账户标签页 {acc_id}")
            switch_res = page.evaluate(
                """(accId) => {
                    const items = Array.from(document.querySelectorAll('.el-tabs__item')).filter(
                        el => el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0
                    );
                    const hit = items.find(el => (el.textContent || '').includes(accId));
                    if (!hit) return {found: false, alreadyActive: false};
                    if (hit.classList.contains('is-active')) return {found: true, alreadyActive: true};
                    hit.scrollIntoView({block: 'center'});
                    hit.click();
                    return {found: true, alreadyActive: false};
                }""",
                acc_id,
            )
            if not switch_res.get("found"):
                raise StepBusinessFailure("预览校验", f"无法切换至账户标签页 {acc_id}")
            if switch_res.get("alreadyActive"):
                activated = True
                break
            try:
                wait_until(
                    lambda: bool(
                        page.evaluate(
                            """(accId) => Array.from(document.querySelectorAll('.el-tabs__item.is-active')).some(
                                el => (el.textContent || '').includes(accId)
                            )""",
                            acc_id,
                        )
                    ),
                    timeout_sec=2.5,
                    poll_sec=POLL_FAST_SEC,
                    err_msg=f"账户标签页 {acc_id} 切换未激活",
                )
                activated = True
                time.sleep(0.2)
                break
            except DomTimeoutError:
                continue
        if not activated:
            raise StepBusinessFailure("预览校验", f"账户标签页 {acc_id} 切换未激活", "重试 3 次仍未激活")

        # 轮询等待该账户预览表格行渲染（单户上限 12 秒，正常 0.1s 内即返回）
        try:
            rows = wait_until(
                lambda: _read_preview_rows(page),
                timeout_sec=12.0,
                poll_sec=0.2,
                err_msg=f"账户 {acc_id} 预览表格为空",
            )
        except DomTimeoutError as exc:
            raise StepBusinessFailure("预览校验", f"账户 {acc_id} 预览表格为空", str(exc)) from exc

        for row_idx, cells in enumerate(rows, start=1):
            total_rows += 1
            row_text = "\n".join(cells)

            ad_name = ""
            for c in cells:
                if re.search(r"_\d{4,8}_\d{4,6}_\d+", c) and "名称:" not in c and "名称：" not in c:
                    ad_name = c.splitlines()[0].strip()
                    break

            m_roi = re.search(r"ROI系数[:：][ \t]*([0-9.]+)", row_text)
            roi_text = m_roi.group(1) if m_roi else ""
            m_pay = re.search(r"付费模式[:：][ \t]*([^\r\n]+)", row_text)
            pay_text = m_pay.group(1).strip() if m_pay else ""
            has_drama_label = bool(re.search(r"推广短剧[:：]", row_text))
            m_drama = re.search(r"推广短剧[:：][ \t]*([^\r\n]+)", row_text)
            target_drama_raw = m_drama.group(1).strip() if m_drama else ""
            if target_drama_raw:
                saw_any_target_drama = True

            if settings.roi_target is not None:
                roi_val = parse_roi_float(roi_text)
                if roi_val is None or abs(roi_val - settings.roi_target) > 1e-6:
                    raise StepBusinessFailure(
                        "预览校验",
                        "预览参数或剧名防串剧校验不通过",
                        f"账户={acc_id} 第{row_idx}行 ROI系数异常: 期望{settings.roi_target}, 实际={roi_text!r}",
                    )

            if settings.pay_mode and settings.pay_mode not in pay_text:
                raise StepBusinessFailure(
                    "预览校验",
                    "预览参数或剧名防串剧校验不通过",
                    f"账户={acc_id} 第{row_idx}行 付费模式异常: 期望{settings.pay_mode}, 实际={pay_text!r}",
                )

            preview_ad_drama = strip_adgroup_name_suffix(ad_name)
            preview_target_drama = strip_target_drama_suffix(target_drama_raw)

            c1 = is_same_drama(group.drama_name, preview_ad_drama, version_keyword=ver_kw)
            if has_drama_label:
                c2 = bool(preview_target_drama) and is_same_drama(
                    group.drama_name, preview_target_drama, version_keyword=ver_kw
                )
            else:
                c2 = True
            c3 = all(is_same_drama(stem, preview_ad_drama, version_keyword=ver_kw) for stem in selected_stems)

            if not (c1 and c2 and c3):
                raise StepBusinessFailure(
                    "预览校验",
                    "预览参数或剧名防串剧校验不通过",
                    f"目标剧:{group.drama_name} | 素材:{selected_stems} | 预览广告组剧名:{preview_ad_drama} | 推广短剧:{preview_target_drama}",
                )

    if total_rows < expected_acc_cnt:
        raise StepBusinessFailure("预览校验", f"总预览广告组数不足 {expected_acc_cnt}", f"实际总行数={total_rows}")

    if not saw_any_target_drama:
        ColorLogger.warn("预览表格所有行均未检测到「推广短剧」字段（已通过广告组剧名与素材主干校验，请留意页面是否改版）")

    ColorLogger.success(f"预览三方防串剧硬校验全部通过！共校验 {expected_acc_cnt} 户 {total_rows} 条广告组记录")


def step7_submit_and_background(
    page: Page,
    settings: AppSettings,
    on_submit_confirmed: Callable[[], None],
) -> None:
    ColorLogger.step("步骤 7：二次确认并转为后台提交")
    dlg = None
    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 点击 [全部提交审核] 打开二次确认弹窗")
        try:
            page.locator("button:has-text('全部提交审核')").first.click(timeout=3_000)
        except Exception as exc:
            ColorLogger.warn(f"第 {attempt}/3 次点击 [全部提交审核] 异常: {exc}")
        try:
            dlg = get_top_overlay(page, title_contains="提交审核", timeout_ms=5_000)
            break
        except DomTimeoutError:
            if attempt == 3:
                raise StepBusinessFailure("提交审核", "打开二次确认弹窗失败", "点击全部提交审核重试 3 次未弹出")
    assert dlg is not None
    wait_loading_done(page, container=dlg, initial_delay_sec=0.1)

    summary = dlg.evaluate(
        """(root) => {
            const headers = Array.from(root.querySelectorAll('.el-table__header-wrapper th')).map(th => (th.textContent || '').trim());
            const rows = Array.from(root.querySelectorAll('.el-table__body-wrapper tbody tr')).filter(tr => tr.getBoundingClientRect().width > 0).map(tr =>
                Array.from(tr.querySelectorAll('td')).map(td => (td.textContent || '').trim())
            );
            return {headers, rows};
        }"""
    )
    headers: list[str] = summary.get("headers") or []
    rows: list[list[str]] = summary.get("rows") or []

    expected_acc_cnt = settings.accounts_per_group
    if len(rows) < expected_acc_cnt:
        # 不提前点取消，留给 runner 先截屏保留错误汇总现场，再由 cleanup_all_overlays 关闭
        raise StepBusinessFailure("提交审核", f"二次确认弹窗汇总行数不足 {expected_acc_cnt}", f"实际行数={len(rows)}")

    def _col(kw: str) -> int:
        return next((i for i, h in enumerate(headers) if kw in h), -1)

    c_target, c_bid, c_roi = _col("转化目标"), _col("出价"), _col("ROI")

    # 始终校验转化目标与出价；仅 ROI 数值比对按 settings.roi_target 开关控制
    for idx, cells in enumerate(rows, start=1):
        t_val = cells[c_target] if 0 <= c_target < len(cells) else ""
        b_val = cells[c_bid] if 0 <= c_bid < len(cells) else ""
        r_val = cells[c_roi] if 0 <= c_roi < len(cells) else ""
        roi_f = parse_roi_float(r_val)
        roi_ok = True if settings.roi_target is None else (roi_f is not None and abs(roi_f - settings.roi_target) <= 1e-6)
        if not ((CONVERT_TARGET_KEYWORD in t_val) and (b_val.strip() == EXPECTED_BID_TEXT) and roi_ok):
            raise StepBusinessFailure(
                "提交审核",
                "二次确认弹窗出价/ROI校验不通过",
                f"第{idx}行: 转化目标={t_val!r}, 出价={b_val!r}, ROI={r_val!r} (期望ROI={settings.roi_target})",
            )

    # 先确认 [确定] 按钮可用，再在触发点击前立即锁定事务水位线（宁可不回收，绝不误回收已提交账户）
    confirm_ready = bool(
        dlg.evaluate(
            """(root) => Array.from(root.querySelectorAll('button')).some(b => {
                const r = b.getBoundingClientRect();
                const cs = getComputedStyle(b);
                return r.width > 0 && r.height > 0 && cs.display !== 'none'
                    && !b.disabled && !b.classList.contains('is-disabled')
                    && (b.textContent || '').replace(/\\s+/g, '') === '确定';
            })"""
        )
    )
    if not confirm_ready:
        raise StepBusinessFailure("提交审核", "二次确认 [确定] 按钮不可用", "提交前检测按钮缺失或禁用")

    on_submit_confirmed()
    ColorLogger.info("事务水位线已锁定（不再回收本组账户），即将点击二次确认 [确定]")
    click_button_in_container(dlg, "确定", exact_no_space=True, timeout_ms=TIMEOUT_NORMAL_MS)

    # 兼容三种情况：
    # 1) 吞点击补点：提交审核弹窗仍开、无素材上传中、无 loading、且 [确定] 未 disabled/is-loading 时每 3s 补点（最多补 2 次，总点击 <= 3）
    # 2) 慢路径：弹出「素材上传中」→ 点击「转为后台提交」（吞点击时最多补点 3 次）→ 等待关闭
    # 3) 快路径：素材已秒传/缓存，未停留「素材上传中」弹窗即直接完成提交
    deadline = time.monotonic() + TIMEOUT_UPLOAD_MODAL_MS / 1000.0
    saw_upload_modal = False
    ever_confirm_progressed = False
    confirm_clicks = 1
    last_confirm_click_ts = time.monotonic()
    bg_click_attempts = 0
    last_bg_click_ts = 0.0
    confirm_closed_since: float | None = None

    while time.monotonic() < deadline:
        upload_open = is_overlay_open(page, "素材上传中")
        confirm_open = is_overlay_open(page, "提交审核")

        if upload_open:
            saw_upload_modal = True
            ever_confirm_progressed = True
            now_t = time.monotonic()
            if bg_click_attempts < 3 and (bg_click_attempts == 0 or (now_t - last_bg_click_ts) >= 3.0):
                bg_click_attempts += 1
                if bg_click_attempts > 1:
                    ColorLogger.warn(f"[重试 {bg_click_attempts}/3] 补点 [转为后台提交]")
                try:
                    upload_dlg = get_top_overlay(page, title_contains="素材上传中", timeout_ms=2_000)
                    click_button_in_container(upload_dlg, "转为后台提交", exact_no_space=True, timeout_ms=2_500)
                    last_bg_click_ts = time.monotonic()
                except DomTimeoutError:
                    # 弹窗可能正好在点击瞬间自然关闭，下一轮循环会检测并正常返回
                    last_bg_click_ts = time.monotonic()
            time.sleep(0.25)
            continue

        if saw_upload_modal:
            # 「素材上传中」已出现过并顺利关闭
            return

        if confirm_open:
            if not ever_confirm_progressed:
                if _has_page_loading(page):
                    ever_confirm_progressed = True
                elif confirm_clicks < 3 and (time.monotonic() - last_confirm_click_ts) >= 3.0:
                    btn_state = page.evaluate(
                        """() => {
                            const dialogs = Array.from(document.querySelectorAll('.el-dialog__wrapper, .el-message-box__wrapper')).filter(el => {
                                const cs = getComputedStyle(el);
                                return cs.display !== 'none' && cs.visibility !== 'hidden' && cs.opacity !== '0'
                                    && el.getBoundingClientRect().width > 80 && (el.textContent || '').includes('提交审核');
                            });
                            if (!dialogs.length) return 'closed';
                            const top = dialogs[dialogs.length - 1];
                            const btn = Array.from(top.querySelectorAll('button')).find(
                                b => b.getBoundingClientRect().width > 0 && (b.textContent || '').replace(/\\s+/g, '') === '确定'
                            );
                            if (!btn) return 'missing';
                            if (btn.disabled || btn.classList.contains('is-disabled') || btn.classList.contains('is-loading')) {
                                return 'busy';
                            }
                            return 'idle';
                        }"""
                    )
                    if btn_state in ("busy", "closed"):
                        ever_confirm_progressed = True
                    elif btn_state == "idle":
                        confirm_clicks += 1
                        last_confirm_click_ts = time.monotonic()
                        ColorLogger.warn(f"[重试 {confirm_clicks}/3] 提交审核 [确定] 疑似被吞，补点 [确定]")
                        try:
                            cur_dlg = get_top_overlay(page, title_contains="提交审核", timeout_ms=2_000)
                            click_button_in_container(cur_dlg, "确定", exact_no_space=True, timeout_ms=2_500)
                        except DomTimeoutError:
                            pass
            time.sleep(0.25)
            continue

        ever_confirm_progressed = True
        if confirm_closed_since is None:
            confirm_closed_since = time.monotonic()
        elif (time.monotonic() - confirm_closed_since) >= 3.0 and not _has_page_loading(page):
            ColorLogger.info("二次确认已关闭且未停留「素材上传中」弹窗，视为快速提交完成")
            return

        time.sleep(0.25)

    raise StepBusinessFailure("提交审核", "等待后台提交完成超时", f"超过 {TIMEOUT_UPLOAD_MODAL_MS // 1000} 秒未完成")

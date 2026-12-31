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
    click_button_in_container,
    get_top_overlay,
    wait_loading_done,
    wait_overlay_closed,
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


def step6_preview_and_verify(
    page: Page,
    group: PairedGroup,
    selected_stems: list[str],
    settings: AppSettings,
) -> None:
    ColorLogger.step("步骤 6：显式点击 [预览广告组] 并执行三方防串剧硬校验")
    page.locator("button:has-text('预览广告组')").first.click()

    # 自适应预览就绪等待：上限 90 秒（创量卡顿也能等住），就绪立即进入下一步（不死睡 11 秒）
    expected_acc_cnt = settings.accounts_per_group
    submit_btn = page.locator("button:has-text('全部提交审核')").first

    def _preview_ready() -> list[dict] | None:
        if submit_btn.count() == 0:
            return None
        ready = submit_btn.evaluate(
            "b => b.getBoundingClientRect().width > 0 && !b.disabled && !b.classList.contains('is-disabled')"
        )
        if not ready:
            return None
        tabs = page.evaluate(
            """() => Array.from(document.querySelectorAll('.el-tabs__item')).filter(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && /\\d{5,}/.test(el.textContent || '');
            }).map((el, idx) => ({
                idx,
                text: (el.textContent || '').trim(),
                active: el.classList.contains('is-active'),
            }))"""
        )
        if len(tabs) >= expected_acc_cnt and all(any(acc in t["text"] for t in tabs) for acc in group.account_ids):
            return tabs
        return None

    time.sleep(0.8)
    wait_loading_done(page, timeout_ms=TIMEOUT_PREVIEW_MS, initial_delay_sec=0.1)
    tabs = wait_until(
        _preview_ready,
        timeout_sec=TIMEOUT_PREVIEW_MS / 1000.0,
        poll_sec=0.3,
        err_msg="等待预览广告组就绪及全部账户标签页超时",
    )
    time.sleep(0.35)

    ver_kw = settings.drama_version_keyword
    total_rows = 0

    for acc_id in group.account_ids:
        # 若该账户标签页已经是激活态（如第 1 户），免点击直接读取；否则切换并等待激活态生效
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

        if not switch_res.get("alreadyActive"):
            wait_until(
                lambda: bool(
                    page.evaluate(
                        """(accId) => Array.from(document.querySelectorAll('.el-tabs__item.is-active')).some(
                            el => (el.textContent || '').includes(accId)
                        )""",
                        acc_id,
                    )
                ),
                timeout_sec=5.0,
                poll_sec=POLL_FAST_SEC,
                err_msg=f"账户标签页 {acc_id} 切换未激活",
            )
            time.sleep(0.2)

        # 轮询等待该账户预览表格行渲染（单户上限 12 秒，正常 0.1s 内即返回）
        rows = wait_until(
            lambda: _read_preview_rows(page),
            timeout_sec=12.0,
            poll_sec=0.2,
            err_msg=f"账户 {acc_id} 预览表格为空",
        )

        for row_idx, cells in enumerate(rows, start=1):
            total_rows += 1
            row_text = "\n".join(cells)

            ad_name = ""
            for c in cells:
                if re.search(r"_\d{4,8}_\d{4,6}_\d+", c) and "名称:" not in c and "名称：" not in c:
                    ad_name = c.splitlines()[0].strip()
                    break

            m_roi = re.search(r"ROI系数[:：]\s*([0-9.]+)", row_text)
            roi_text = m_roi.group(1) if m_roi else ""
            m_pay = re.search(r"付费模式[:：]\s*([^\r\n]+)", row_text)
            pay_text = m_pay.group(1).strip() if m_pay else ""
            m_drama = re.search(r"推广短剧[:：]\s*([^\r\n]+)", row_text)
            target_drama_raw = m_drama.group(1).strip() if m_drama else ""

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
            c2 = (not preview_target_drama) or is_same_drama(group.drama_name, preview_target_drama, version_keyword=ver_kw)
            c3 = all(is_same_drama(stem, preview_ad_drama, version_keyword=ver_kw) for stem in selected_stems)

            if not (c1 and c2 and c3):
                raise StepBusinessFailure(
                    "预览校验",
                    "预览参数或剧名防串剧校验不通过",
                    f"目标剧:{group.drama_name} | 素材:{selected_stems} | 预览广告组剧名:{preview_ad_drama} | 推广短剧:{preview_target_drama}",
                )

    if total_rows < expected_acc_cnt:
        raise StepBusinessFailure("预览校验", f"总预览广告组数不足 {expected_acc_cnt}", f"实际总行数={total_rows}")

    ColorLogger.success(f"预览三方防串剧硬校验全部通过！共校验 {expected_acc_cnt} 户 {total_rows} 条广告组记录")


def step7_submit_and_background(
    page: Page,
    settings: AppSettings,
    on_submit_confirmed: Callable[[], None],
) -> None:
    ColorLogger.step("步骤 7：二次确认并转为后台提交")
    page.locator("button:has-text('全部提交审核')").first.click()
    dlg = get_top_overlay(page, title_contains="提交审核", timeout_ms=TIMEOUT_NORMAL_MS)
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
        click_button_in_container(dlg, "取消")
        raise StepBusinessFailure("提交审核", f"二次确认弹窗汇总行数不足 {expected_acc_cnt}", f"实际行数={len(rows)}")

    def _col(kw: str) -> int:
        return next((i for i, h in enumerate(headers) if kw in h), -1)

    c_target, c_bid, c_roi = _col("转化目标"), _col("出价"), _col("ROI")

    if settings.roi_target is not None:
        for idx, cells in enumerate(rows, start=1):
            t_val = cells[c_target] if 0 <= c_target < len(cells) else ""
            b_val = cells[c_bid] if 0 <= c_bid < len(cells) else ""
            r_val = cells[c_roi] if 0 <= c_roi < len(cells) else ""
            roi_f = parse_roi_float(r_val)
            if not (
                (CONVERT_TARGET_KEYWORD in t_val)
                and (b_val.strip() == EXPECTED_BID_TEXT)
                and (roi_f is not None and abs(roi_f - settings.roi_target) <= 1e-6)
            ):
                click_button_in_container(dlg, "取消")
                raise StepBusinessFailure(
                    "提交审核",
                    "二次确认弹窗出价/ROI校验不通过",
                    f"第{idx}行: 转化目标={t_val!r}, 出价={b_val!r}, ROI={r_val!r} (期望={settings.roi_target})",
                )

    click_button_in_container(dlg, "确定")
    on_submit_confirmed()
    ColorLogger.info("已点击二次确认 [确定]，事务水位线已锁定（不再回收本组账户）")

    upload_dlg = get_top_overlay(page, title_contains="素材上传中", timeout_ms=TIMEOUT_UPLOAD_MODAL_MS)
    click_button_in_container(upload_dlg, "转为后台提交", exact_no_space=True, timeout_ms=TIMEOUT_NORMAL_MS)
    wait_overlay_closed(page, "素材上传中", timeout_ms=TIMEOUT_UPLOAD_MODAL_MS)

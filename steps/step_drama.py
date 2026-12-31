"""步骤 5：严格先同步短剧一次 + 动态搜索/版本匹配 + 15 秒慢展开容错 + 优先 1-1 兜底 -1。"""

from __future__ import annotations

import re
import time

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError

from config import (
    AppSettings,
    EPISODE_1_1_PATTERN,
    EPISODE_FALLBACK_1_PATTERN,
    POLL_FAST_SEC,
    SYNC_POLL_RETRY_MAX,
    SYNC_POLL_WAIT_SEC,
    TIMEOUT_LONG_MS,
    TIMEOUT_NORMAL_MS,
)
from dom_engine import (
    click_button_in_container,
    get_top_overlay,
    has_ks_series_check_icon,
    select_el_dropdown_option,
    wait_list_stable,
    wait_loading_done,
    wait_overlay_closed,
    wait_until,
)
from grouper import PairedGroup, is_same_drama
from reporters import ColorLogger
from steps.common import StepBusinessFailure

_EPISODE_1_1_RE = re.compile(EPISODE_1_1_PATTERN)
_EPISODE_FALLBACK_1_RE = re.compile(EPISODE_FALLBACK_1_PATTERN)


def _search_drama_in_dialog(page: Page, dlg, drama_name: str, search_type: str) -> None:
    type_input = dlg.locator(".cl-search-input__select input").first
    if (type_input.input_value() or "").strip() != search_type:
        type_input.click()
        time.sleep(0.18)
        select_el_dropdown_option(page, search_type, exact=True)
        time.sleep(0.15)

    kw_input = dlg.locator(".cl-search-input input:not([readonly])").first
    kw_input.click()
    kw_input.fill("")
    kw_input.fill(drama_name)
    submit_btn = dlg.locator(".cl-search-input button.cl-search-input__submit").first

    def _is_drama_resp(resp) -> bool:
        url = (resp.url or "").lower()
        return resp.request.method in ("GET", "POST") and (
            "drama" in url or "series" in url or "playlet" in url or "list" in url or "episode" in url
        )

    try:
        with page.expect_response(_is_drama_resp, timeout=TIMEOUT_NORMAL_MS):
            if submit_btn.count() > 0:
                submit_btn.click()
            else:
                kw_input.press("Enter")
    except PlaywrightTimeoutError:
        pass
    wait_list_stable(page, container=dlg, timeout_ms=TIMEOUT_NORMAL_MS)


def _read_drama_version_items(dlg) -> list[dict]:
    return dlg.evaluate(
        """(root) => {
            const items = Array.from(root.querySelectorAll('.list-checkbox-container .list > div'));
            return items.map((el, dom_idx) => {
                const title = (el.querySelector('.package__title')?.textContent || '').trim();
                const subtitle = (el.querySelector('.package__subtitle')?.textContent || '').trim();
                const codes = Array.from(el.querySelectorAll('.package__code')).map(c => (c.textContent || '').trim());
                const dramaId = codes[0] || '';
                const versionId = codes[1] || '';
                const versionName = (subtitle && subtitle !== '--' && subtitle !== '-') ? subtitle : '';
                return {
                    dom_idx,
                    drama_title: title,
                    drama_id: dramaId,
                    version_name: versionName,
                    version_id: versionId,
                    uid: `${dramaId}_${versionId}_${versionName || title}`,
                };
            }).filter(x => x.drama_title || x.version_name);
        }"""
    )


def step5_sync_and_select_drama(page: Page, group: PairedGroup, settings: AppSettings) -> str:
    ColorLogger.step(f"步骤 5：同步短剧并选择 `{group.drama_name}` 的 1-1（兜底 -1）剧集")
    page.locator("button:has-text('配置快手号与剧集')").first.click()
    dlg = get_top_overlay(page, title_contains="配置快手号与剧集")
    wait_loading_done(page, container=dlg, initial_delay_sec=0.15)

    # 1. 严禁修改 选择快手号；确保 短剧分配方式 = 全部相同
    dlg.evaluate(
        """(root) => {
            const opt = Array.from(root.querySelectorAll('.el-radio-button, .el-radio')).find(
                e => e.getBoundingClientRect().width > 0 && (e.textContent || '').trim() === '全部相同'
            );
            if (opt && !opt.classList.contains('is-active') && !opt.classList.contains('is-checked')) opt.click();
        }"""
    )

    # 2. 清空上一组右侧已选残留
    selected_card = dlg.locator(".selected-card").first
    if selected_card.count() > 0 and "0/1" not in re.sub(r"\s+", "", selected_card.inner_text() or ""):
        ColorLogger.info("清空上一组已选短剧残留")
        click_button_in_container(selected_card, "清空")
        wait_until(
            lambda: "0/1" in re.sub(r"\s+", "", selected_card.inner_text() or ""),
            timeout_sec=4.0,
            err_msg="清空上一组已选短剧未归零",
        )

    # 3. 同步前快照
    _search_drama_in_dialog(page, dlg, group.drama_name, settings.drama_search_type)
    before_ids = {item["uid"] for item in _read_drama_version_items(dlg)}
    ColorLogger.info(f"同步前快照：匹配到 {len(before_ids)} 个条目")

    # 4. 严格执行同步（每次必先同步一次）
    sync_mode = settings.drama_sync_mode
    click_button_in_container(dlg, "同步")
    sync_dlg = get_top_overlay(page, title_contains="同步短剧")
    sync_dlg.evaluate(
        """(root, modeText) => {
            const el = Array.from(root.querySelectorAll('*')).find(
                e => e.getBoundingClientRect().width > 0 && (e.textContent || '').trim() === modeText
            );
            if (el) el.click();
        }""",
        sync_mode,
    )
    time.sleep(0.2)
    if sync_mode == "按短剧版本名称同步":
        kw_input = sync_dlg.locator("input[placeholder*='短剧版本名称'], input.el-input__inner").first
        kw_input.fill("")
        kw_input.fill(group.drama_name)
    elif sync_mode == "按短剧数量同步":
        cnt_input = sync_dlg.locator("input.el-input__inner").first
        if cnt_input.count() > 0:
            cnt_input.fill("")
            cnt_input.fill(str(settings.drama_sync_count))
    click_button_in_container(sync_dlg, "开始同步")

    wait_overlay_closed(page, "同步短剧", timeout_ms=TIMEOUT_LONG_MS)

    # 5. 同步后搜索与防入库延迟轮询刷新
    dlg = get_top_overlay(page, title_contains="配置快手号与剧集")
    _search_drama_in_dialog(page, dlg, group.drama_name, settings.drama_search_type)

    ver_kw = settings.drama_version_keyword
    chosen_item = None
    for attempt in range(SYNC_POLL_RETRY_MAX + 1):
        after_items = _read_drama_version_items(dlg)
        homologous = [
            it for it in after_items
            if is_same_drama(group.drama_name, it["version_name"] or it["drama_title"], version_keyword=ver_kw)
        ]
        kw_items = (
            [it for it in homologous if ver_kw.lower() in (it["version_name"] or "").lower()]
            if ver_kw
            else []
        )
        new_items = [it for it in homologous if it["uid"] not in before_ids]

        if homologous and (kw_items or new_items or attempt == SYNC_POLL_RETRY_MAX):
            chosen_item = kw_items[0] if kw_items else (new_items[0] if new_items else homologous[0])
            break

        if attempt < SYNC_POLL_RETRY_MAX:
            ColorLogger.info(
                f"未发现 {ver_kw or '目标'} 或新增同源版本，等待 {SYNC_POLL_WAIT_SEC}s 后刷新重试 ({attempt + 1}/{SYNC_POLL_RETRY_MAX})"
            )
            time.sleep(SYNC_POLL_WAIT_SEC)
            click_button_in_container(dlg, "刷新")
            wait_list_stable(page, container=dlg)

    if not chosen_item:
        raise StepBusinessFailure("同步短剧", "同步后无匹配短剧版本", f"剧名={group.drama_name}")

    matched_version = chosen_item["version_name"] or chosen_item["drama_title"]
    ColorLogger.info(f"命中短剧版本: {matched_version} (ID={chosen_item['version_id']})")

    # 6. 展开选中的短剧版本（15 秒耐心等待防卡顿，已展开绝不误点折叠）
    time.sleep(0.35)
    dlg.evaluate(
        """(root, targetIdx) => {
            const items = Array.from(root.querySelectorAll('.list-checkbox-container .list > div'));
            const target = items[targetIdx];
            if (!target) return;
            const pkg = target.querySelector('.package') || target;
            pkg.scrollIntoView({block: 'center'});
            if (!target.querySelector('.el-icon-arrow-down')) {
                (target.querySelector('.el-icon-arrow') || pkg).click();
            }
        }""",
        chosen_item["dom_idx"],
    )
    wait_loading_done(page, container=dlg, timeout_ms=TIMEOUT_NORMAL_MS, initial_delay_sec=0.15)

    episodes: list[dict] = []
    ep_start = time.monotonic()
    ep_deadline = ep_start + 15.0
    last_retry = ep_start
    while time.monotonic() < ep_deadline:
        ep_state = dlg.evaluate(
            """(root, targetIdx) => {
                const target = root.querySelectorAll('.list-checkbox-container .list > div')[targetIdx];
                if (!target) return {open: false, episodes: []};
                const isOpen = !!target.querySelector('.el-icon-arrow-down');
                const cbs = Array.from(target.querySelectorAll('.el-checkbox')).filter(c => c.getBoundingClientRect().width > 0);
                return {
                    open: isOpen,
                    episodes: cbs.map((c, idx) => ({
                        idx,
                        text: (c.textContent || '').trim(),
                        disabled: c.classList.contains('is-disabled'),
                        checked: c.classList.contains('is-checked'),
                    })),
                };
            }""",
            chosen_item["dom_idx"],
        )
        episodes = ep_state.get("episodes") or []
        if episodes:
            break
        now_t = time.monotonic()
        if not ep_state.get("open") and (now_t - last_retry) >= 3.0:
            last_retry = now_t
            ColorLogger.info("检测到短剧版本尚未展开，补点展开箭头并继续等待...")
            dlg.evaluate(
                """(root, targetIdx) => {
                    const target = root.querySelectorAll('.list-checkbox-container .list > div')[targetIdx];
                    const arrow = target?.querySelector('.el-icon-arrow') || target?.querySelector('.package');
                    if (arrow) arrow.click();
                }""",
                chosen_item["dom_idx"],
            )
        time.sleep(0.3)

    ep_hit = next((ep for ep in episodes if not ep["disabled"] and _EPISODE_1_1_RE.search(ep["text"])), None)
    if not ep_hit:
        ep_hit = next((ep for ep in episodes if not ep["disabled"] and _EPISODE_FALLBACK_1_RE.search(ep["text"])), None)
        if ep_hit:
            ColorLogger.info(f"未找到 1-1 剧集，已兜底命中 `-1` 剧集: {ep_hit['text']}")
    if not ep_hit:
        raise StepBusinessFailure(
            "同步短剧",
            "无可用1-1或-1剧集",
            f"版本={matched_version}, 展开剧集={[e['text'] for e in episodes[:10]]}",
        )

    if not ep_hit["checked"]:
        dlg.evaluate(
            """(root, {targetIdx, epIdx}) => {
                const target = root.querySelectorAll('.list-checkbox-container .list > div')[targetIdx];
                const cbs = Array.from(target.querySelectorAll('.el-checkbox')).filter(c => c.getBoundingClientRect().width > 0);
                if (cbs[epIdx]) cbs[epIdx].click();
            }""",
            {"targetIdx": chosen_item["dom_idx"], "epIdx": ep_hit["idx"]},
        )

    wait_until(
        lambda: "1/1" in re.sub(r"\s+", "", dlg.locator(".selected-card").first.inner_text() or ""),
        timeout_sec=4.0,
        err_msg="勾选剧集后右侧未显示已选 1/1",
    )

    # 7. 付费模式检查
    pay_target = settings.pay_mode
    pay_input = dlg.locator("input[placeholder='请选择付费模式']:visible").first
    if pay_target and pay_input.count() > 0 and (pay_input.input_value() or "").strip() != pay_target:
        ColorLogger.info(f"切换付费模式 → {pay_target!r}")
        pay_input.click()
        time.sleep(0.2)
        select_el_dropdown_option(page, pay_target, exact=True)

    click_button_in_container(dlg, "确定")
    wait_overlay_closed(page, "配置快手号与剧集", timeout_ms=TIMEOUT_NORMAL_MS)
    wait_loading_done(page, timeout_ms=TIMEOUT_NORMAL_MS, initial_delay_sec=0.1)

    try:
        wait_until(lambda: has_ks_series_check_icon(page), timeout_sec=4.0, poll_sec=POLL_FAST_SEC)
    except Exception:
        ColorLogger.warn("配置快手号与剧集关闭后未检测到绿色对勾图标，请留意页面状态")

    ColorLogger.success(f"短剧与剧集配置完成: {matched_version} ({ep_hit['text']})")
    return matched_version

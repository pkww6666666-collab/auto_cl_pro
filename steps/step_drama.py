"""步骤 5：严格先同步短剧一次 + 动态搜索/版本匹配 + 15 秒慢展开容错 + 优先 1-1 兜底 -1。"""

from __future__ import annotations

import re
import time

from playwright.sync_api import Locator, Page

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
    DomTimeoutError,
    click_button_and_wait_overlay_closed,
    click_button_in_container,
    get_top_overlay,
    has_ks_series_check_icon,
    is_overlay_open,
    select_el_dropdown_option,
    wait_list_stable,
    wait_loading_done,
    wait_until,
)
from grouper import PairedGroup, is_same_drama
from reporters import ColorLogger
from steps.common import StepBusinessFailure

_EPISODE_1_1_RE = re.compile(EPISODE_1_1_PATTERN)
_EPISODE_FALLBACK_1_RE = re.compile(EPISODE_FALLBACK_1_PATTERN)


def _locate_drama_search_input(dlg: Locator) -> Locator | None:
    found = dlg.evaluate(
        """(root) => {
            root.querySelectorAll('[data-autocl-drama-search]').forEach(el => el.removeAttribute('data-autocl-drama-search'));
            const box = root.querySelector('.cl-search-input');
            if (!box) return false;
            const inputs = Array.from(box.querySelectorAll('input')).filter(inp => {
                if (inp.closest('.el-select')) return false;
                if (inp.readOnly || inp.disabled) return false;
                const cs = getComputedStyle(inp);
                const r = inp.getBoundingClientRect();
                return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
            });
            if (!inputs.length) return false;
            inputs[0].setAttribute('data-autocl-drama-search', '1');
            return true;
        }"""
    )
    return dlg.locator('input[data-autocl-drama-search="1"]').first if found else None


def _fill_drama_search_keyword(dlg: Locator, drama_name: str, max_retries: int = 3) -> Locator:
    last_val: str | None = None
    for attempt in range(1, max_retries + 1):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/{max_retries}] 短剧弹窗输入剧名: {drama_name!r}")
        kw_input = _locate_drama_search_input(dlg)
        if kw_input is None:
            time.sleep(0.25)
            continue
        try:
            dlg.evaluate(
                """(root) => {
                    const box = root.querySelector('.cl-search-input');
                    if (!box) return;
                    const clears = Array.from(box.querySelectorAll('.el-input__clear')).filter(el => {
                        if (el.closest('.el-select')) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    });
                    if (clears.length) clears[0].click();
                }"""
            )
            kw_input.click(timeout=2_500)
            kw_input.press("Control+a")
            kw_input.press("Backspace")
            kw_input.fill(drama_name)
            time.sleep(0.15)
            last_val = kw_input.input_value()
            if last_val == drama_name:
                return kw_input
            ColorLogger.warn(f"短剧搜索框回读不一致: 期望={drama_name!r}, 实际={last_val!r}")
        except Exception as exc:
            ColorLogger.warn(f"短剧搜索框输入异常: {exc}")
        time.sleep(0.2)

    raise StepBusinessFailure("同步短剧", "短剧搜索框输入剧名失败", f"期望={drama_name!r}, 实际={last_val!r}")


def _search_drama_in_dialog(page: Page, dlg: Locator, drama_name: str, search_type: str, max_retries: int = 3) -> None:
    # 1. 切换搜索类型并回读校验
    type_input = dlg.locator(".cl-search-input__select input").first
    if type_input.count() > 0:
        for attempt in range(1, 4):
            if (type_input.input_value() or "").strip() == search_type:
                break
            if attempt > 1:
                ColorLogger.warn(f"[重试 {attempt}/3] 切换短剧搜索类型 → {search_type!r}")
            type_input.click(timeout=2_500)
            time.sleep(0.18)
            select_el_dropdown_option(page, search_type, exact=True)
            time.sleep(0.15)
        if (type_input.input_value() or "").strip() != search_type:
            raise StepBusinessFailure("同步短剧", "切换短剧搜索类型失败", f"期望={search_type!r}")

    before_uids = [it["uid"] for it in _read_drama_version_items(dlg)]
    _fill_drama_search_keyword(dlg, drama_name, max_retries=3)

    api_hits: list[str] = []

    def _on_response(resp) -> None:
        try:
            req = resp.request
            if req.method not in ("GET", "POST") or req.resource_type not in ("xhr", "fetch"):
                return
            url = (resp.url or "").lower()
            if any(k in url for k in ("drama", "series", "playlet", "episode")):
                api_hits.append(url)
        except Exception:
            pass

    page.on("response", _on_response)
    try:
        for attempt in range(1, max_retries + 1):
            if attempt > 1:
                ColorLogger.warn(f"[重试 {attempt}/{max_retries}] 触发短剧列表搜索: {drama_name!r}")

            kw_input = _locate_drama_search_input(dlg)
            if kw_input is None or (kw_input.input_value() or "") != drama_name:
                kw_input = _fill_drama_search_keyword(dlg, drama_name, max_retries=3)

            submit_btn = dlg.locator(".cl-search-input button.cl-search-input__submit").first
            has_btn = submit_btn.count() > 0
            api_hits.clear()

            if attempt == 1:
                try:
                    if has_btn:
                        submit_btn.click(timeout=3_000)
                    else:
                        kw_input.press("Enter")
                except Exception as exc:
                    ColorLogger.warn(f"第 1 次触发短剧搜索异常: {exc}")
            elif attempt == 2:
                try:
                    kw_input.focus()
                    kw_input.press("Enter")
                except Exception:
                    pass
                if has_btn:
                    try:
                        submit_btn.click(timeout=3_000)
                    except Exception:
                        pass
            else:
                if has_btn:
                    try:
                        submit_btn.click(timeout=2_500)
                    except Exception:
                        pass
                    dlg.evaluate(
                        """(root) => {
                            const b = root.querySelector('.cl-search-input button.cl-search-input__submit');
                            if (b && !b.disabled) b.click();
                        }"""
                    )
                else:
                    try:
                        kw_input.focus()
                        kw_input.press("Enter")
                    except Exception:
                        pass

            poll_deadline = time.monotonic() + 6.0
            saw_loading = False
            stable_confirm = 0
            refreshed = False

            while time.monotonic() < poll_deadline:
                loading = bool(
                    dlg.evaluate(
                        """(root) => Array.from(root.querySelectorAll('.el-loading-mask')).some(el => {
                            const cs = getComputedStyle(el);
                            const r = el.getBoundingClientRect();
                            return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
                        })"""
                    )
                )
                if loading:
                    saw_loading = True
                    stable_confirm = 0
                    time.sleep(0.2)
                    continue

                cur_uids = [it["uid"] for it in _read_drama_version_items(dlg)]
                if cur_uids != before_uids:
                    refreshed = True
                    break
                if len(api_hits) > 0 or saw_loading:
                    stable_confirm += 1
                    if stable_confirm >= 2:
                        refreshed = True
                        break
                time.sleep(0.22)

            if refreshed:
                wait_list_stable(page, container=dlg, timeout_ms=TIMEOUT_NORMAL_MS)
                return
    finally:
        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass

    raise StepBusinessFailure("同步短剧", "短剧搜索未生效", f"剧名={drama_name!r}，重试 {max_retries} 次未确认列表刷新")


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
    dlg = None
    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 点击 [配置快手号与剧集] 打开短剧弹窗")
        try:
            page.locator("button:has-text('配置快手号与剧集')").first.click(timeout=3_000)
            dlg = get_top_overlay(page, title_contains="配置快手号与剧集", timeout_ms=5_000)
            break
        except Exception:
            if attempt == 3:
                raise StepBusinessFailure("同步短剧", "打开配置快手号与剧集弹窗失败", "重试 3 次未弹出")
    assert dlg is not None
    wait_loading_done(page, container=dlg, initial_delay_sec=0.15)

    # 1. 严禁修改 选择快手号；确保 短剧分配方式 = 全部相同（带状态校验）
    for attempt in range(1, 4):
        alloc_ok = bool(
            dlg.evaluate(
                """(root) => {
                    const opt = Array.from(root.querySelectorAll('.el-radio-button, .el-radio')).find(
                        e => e.getBoundingClientRect().width > 0 && (e.textContent || '').trim() === '全部相同'
                    );
                    if (!opt) return true;
                    if (!opt.classList.contains('is-active') && !opt.classList.contains('is-checked')) opt.click();
                    return opt.classList.contains('is-active') || opt.classList.contains('is-checked');
                }"""
            )
        )
        if alloc_ok:
            break
        time.sleep(0.15)

    # 2. 清空上一组右侧已选残留（重试 3 次）
    selected_card = dlg.locator(".selected-card").first
    if selected_card.count() > 0 and "0/1" not in re.sub(r"\s+", "", selected_card.inner_text() or ""):
        ColorLogger.info("清空上一组已选短剧残留")
        cleared_ok = False
        for attempt in range(1, 4):
            if attempt > 1:
                ColorLogger.warn(f"[重试 {attempt}/3] 清空上一组已选短剧")
            try:
                click_button_in_container(selected_card, "清空", timeout_ms=3_000)
                wait_until(
                    lambda: "0/1" in re.sub(r"\s+", "", selected_card.inner_text() or ""),
                    timeout_sec=3.0,
                    err_msg="清空上一组已选短剧未归零",
                )
                cleared_ok = True
                break
            except DomTimeoutError:
                continue
        if not cleared_ok:
            raise StepBusinessFailure("同步短剧", "清空上一组已选短剧未归零")

    # 3. 同步前快照
    _search_drama_in_dialog(page, dlg, group.drama_name, settings.drama_search_type)
    before_ids = {item["uid"] for item in _read_drama_version_items(dlg)}
    ColorLogger.info(f"同步前快照：匹配到 {len(before_ids)} 个条目")

    # 4. 严格执行同步（每次必先同步一次；弹窗输入回读校验 + 吞点击补点）
    sync_mode = settings.drama_sync_mode
    sync_dlg = None
    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 点击 [同步] 打开同步短剧弹窗")
        try:
            click_button_in_container(dlg, "同步", timeout_ms=3_000)
            sync_dlg = get_top_overlay(page, title_contains="同步短剧", timeout_ms=5_000)
            break
        except DomTimeoutError:
            if attempt == 3:
                raise StepBusinessFailure("同步短剧", "打开同步短剧弹窗失败", "重试 3 次未弹出")
    assert sync_dlg is not None

    # 精确点击同步方式单选框并校验选中态
    for attempt in range(1, 4):
        mode_ok = bool(
            sync_dlg.evaluate(
                """(root, modeText) => {
                    const radios = Array.from(root.querySelectorAll('.el-radio, .el-radio-button')).filter(
                        e => e.getBoundingClientRect().width > 0 && (e.textContent || '').trim() === modeText
                    );
                    if (radios.length) {
                        const r = radios[0];
                        if (!r.classList.contains('is-checked') && !r.classList.contains('is-active')) r.click();
                        return r.classList.contains('is-checked') || r.classList.contains('is-active');
                    }
                    const fb = Array.from(root.querySelectorAll('label, span, div')).find(
                        e => e.children.length === 0 && e.getBoundingClientRect().width > 0 && (e.textContent || '').trim() === modeText
                    );
                    if (fb) { fb.click(); return true; }
                    return false;
                }""",
                sync_mode,
            )
        )
        if mode_ok:
            break
        time.sleep(0.18)
    time.sleep(0.2)

    if sync_mode == "按短剧版本名称同步":
        filled_ok = False
        for attempt in range(1, 4):
            if attempt > 1:
                ColorLogger.warn(f"[重试 {attempt}/3] 同步弹窗填入剧名: {group.drama_name!r}")
            kw_input = sync_dlg.locator("input[placeholder*='短剧版本名称']:visible, input.el-input__inner:visible").first
            if kw_input.count() == 0:
                time.sleep(0.2)
                continue
            kw_input.click(timeout=2_500)
            kw_input.fill("")
            kw_input.fill(group.drama_name)
            time.sleep(0.12)
            if (kw_input.input_value() or "") == group.drama_name:
                filled_ok = True
                break
        if not filled_ok:
            raise StepBusinessFailure("同步短剧", "同步弹窗输入剧名失败", f"剧名={group.drama_name!r}")
    elif sync_mode == "按短剧数量同步":
        target_cnt_str = str(settings.drama_sync_count)
        for attempt in range(1, 4):
            cnt_input = sync_dlg.locator("input.el-input__inner:visible").first
            if cnt_input.count() == 0:
                break
            cnt_input.fill("")
            cnt_input.fill(target_cnt_str)
            time.sleep(0.12)
            if (cnt_input.input_value() or "").strip() == target_cnt_str:
                break

    # 点击 [开始同步] 并等待关闭：若按钮未进入 loading/disabled 且弹窗仍开，补点最多 3 次
    click_button_in_container(sync_dlg, "开始同步")
    sync_deadline = time.monotonic() + TIMEOUT_LONG_MS / 1000.0
    sync_clicks = 1
    last_sync_click = time.monotonic()
    sync_closed = False
    while time.monotonic() < sync_deadline:
        if not is_overlay_open(page, "同步短剧"):
            sync_closed = True
            break
        if sync_clicks < 3 and (time.monotonic() - last_sync_click) >= 3.0:
            btn_idle = bool(
                page.evaluate(
                    """() => {
                        const btns = Array.from(document.querySelectorAll('.el-dialog__wrapper button')).filter(
                            b => b.getBoundingClientRect().width > 0 && (b.textContent || '').replace(/\\s+/g, '') === '开始同步'
                        );
                        if (!btns.length) return false;
                        const b = btns[btns.length - 1];
                        return !b.disabled && !b.classList.contains('is-disabled') && !b.classList.contains('is-loading');
                    }"""
                )
            )
            if btn_idle:
                sync_clicks += 1
                last_sync_click = time.monotonic()
                ColorLogger.warn(f"[重试 {sync_clicks}/3] 补点 [开始同步]")
                try:
                    cur_sync = get_top_overlay(page, title_contains="同步短剧", timeout_ms=2_000)
                    click_button_in_container(cur_sync, "开始同步", timeout_ms=2_000)
                except Exception:
                    pass
        time.sleep(0.25)

    if not sync_closed:
        raise StepBusinessFailure("同步短剧", "同步短剧弹窗超时未关闭", f"超过 {TIMEOUT_LONG_MS // 1000}s")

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

    # 勾选剧集：原生点击优先 + JS 兜底，重试 3 次并校验右侧已选卡片为 1/1 且与目标剧同源（容忍前端省略号截断）
    candidate_names = [n for n in (group.drama_name, matched_version, chosen_item["drama_title"]) if n]

    def _selected_card_ready() -> bool:
        card_txt = dlg.locator(".selected-card").first.inner_text() or ""
        if "1/1" not in re.sub(r"\s+", "", card_txt):
            return False
        if matched_version in card_txt or (chosen_item["drama_title"] and chosen_item["drama_title"] in card_txt):
            return True
        for raw_line in card_txt.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if "..." in line or "…" in line:
                prefix = re.split(r"\.{3,}|…+", line, maxsplit=1)[0].strip()
                if len(prefix) >= 4 and any(cand.startswith(prefix) for cand in candidate_names):
                    return True
            elif is_same_drama(group.drama_name, line, version_keyword=ver_kw):
                return True
        return False

    ep_checked_ok = _selected_card_ready()
    for attempt in range(1, 4):
        if ep_checked_ok:
            break
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 勾选剧集 {ep_hit['text']!r}")
        marked = bool(
            dlg.evaluate(
                """(root, {targetIdx, epIdx}) => {
                    root.querySelectorAll('[data-autocl-ep-cb]').forEach(el => el.removeAttribute('data-autocl-ep-cb'));
                    const target = root.querySelectorAll('.list-checkbox-container .list > div')[targetIdx];
                    if (!target) return false;
                    const cbs = Array.from(target.querySelectorAll('.el-checkbox')).filter(c => c.getBoundingClientRect().width > 0);
                    const cb = cbs[epIdx];
                    if (!cb) return false;
                    cb.scrollIntoView({block: 'center'});
                    if (cb.classList.contains('is-checked')) return true;
                    cb.setAttribute('data-autocl-ep-cb', '1');
                    return true;
                }""",
                {"targetIdx": chosen_item["dom_idx"], "epIdx": ep_hit["idx"]},
            )
        )
        if marked:
            cb_loc = dlg.locator('[data-autocl-ep-cb="1"]').first
            if cb_loc.count() > 0:
                try:
                    cb_loc.click(timeout=2_500)
                except Exception:
                    dlg.evaluate("root => root.querySelector('[data-autocl-ep-cb=\"1\"]')?.click()")
        try:
            wait_until(_selected_card_ready, timeout_sec=3.0, err_msg="勾选剧集后右侧未显示目标剧 1/1")
            ep_checked_ok = True
            break
        except DomTimeoutError:
            continue

    if not ep_checked_ok:
        raise StepBusinessFailure("同步短剧", "勾选剧集后右侧已选校验失败", f"期望={matched_version} (1/1)")

    # 7. 付费模式检查与回读确认
    pay_target = settings.pay_mode
    if pay_target:
        pay_input = dlg.locator("input[placeholder='请选择付费模式']:visible").first
        if pay_input.count() > 0:
            for attempt in range(1, 4):
                if (pay_input.input_value() or "").strip() == pay_target:
                    break
                if attempt > 1:
                    ColorLogger.warn(f"[重试 {attempt}/3] 切换付费模式 → {pay_target!r}")
                else:
                    ColorLogger.info(f"切换付费模式 → {pay_target!r}")
                pay_input.click(timeout=2_500)
                time.sleep(0.2)
                select_el_dropdown_option(page, pay_target, exact=True)
                time.sleep(0.15)
            if (pay_input.input_value() or "").strip() != pay_target:
                raise StepBusinessFailure(
                    "同步短剧",
                    "付费模式切换失败",
                    f"期望={pay_target!r}, 实际={(pay_input.input_value() or '').strip()!r}",
                )

    try:
        click_button_and_wait_overlay_closed(
            page,
            overlay_title_contains="配置快手号与剧集",
            btn_text="确定",
            exact_no_space=True,
            max_retries=3,
            close_timeout_ms=4_000,
            action_label="确定短剧与剧集配置并关闭弹窗",
        )
    except DomTimeoutError as exc:
        raise StepBusinessFailure("同步短剧", "确定短剧配置弹窗未关闭", str(exc)) from exc

    wait_loading_done(page, timeout_ms=TIMEOUT_NORMAL_MS, initial_delay_sec=0.1)

    try:
        wait_until(lambda: has_ks_series_check_icon(page), timeout_sec=4.0, poll_sec=POLL_FAST_SEC)
    except Exception:
        ColorLogger.warn("配置快手号与剧集关闭后未检测到绿色对勾图标，请留意页面状态")

    ColorLogger.success(f"短剧与剧集配置完成: {matched_version} ({ep_hit['text']})")
    return matched_version

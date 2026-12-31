"""步骤 1（清空上一轮素材）与步骤 3（页面级筛选缓存 + 防真空期搜索 + 双重勾选校验）。"""

from __future__ import annotations

import re
import time

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError

from config import (
    AppSettings,
    CREATIVE_GROUP_VIDEO_COUNT,
    POLL_FAST_SEC,
    TIMEOUT_LONG_MS,
    TIMEOUT_NORMAL_MS,
    TIMEOUT_SHORT_MS,
)
from dom_engine import (
    click_button_in_container,
    click_column_header_button,
    get_column_selected_text,
    get_top_overlay,
    get_top_popper,
    select_el_dropdown_option,
    wait_list_stable,
    wait_loading_done,
    wait_overlay_closed,
    wait_until,
)
from grouper import PairedGroup, extract_material_stem, is_same_drama
from reporters import ColorLogger
from steps.common import StepBusinessFailure


def step1_clear_previous_materials(page: Page, snapshot: dict) -> None:
    ColorLogger.step("步骤 1：检查并清空上一轮创意素材残留")
    status = snapshot["materialStatus"]
    if "0组" in status:
        ColorLogger.info("创意素材已为 0 组，无需清空")
        return

    ColorLogger.info(f"检测到上一轮素材残留（{status}），精确点击 `创意素材` 列 [清空]")
    click_column_header_button(page, "创意素材", "清空")
    wait_until(
        lambda: "0组" in get_column_selected_text(page, "创意素材"),
        timeout_sec=TIMEOUT_SHORT_MS / 1000.0,
        err_msg="点击清空后创意素材未归零",
    )
    ColorLogger.success("创意素材已清空归零（已选：0组）")


def _ensure_material_drawer_config(drawer) -> None:
    drawer.evaluate(
        """(root, videoPerGroup) => {
            for (const txt of ['手动选取素材', '全账户复用']) {
                const el = Array.from(root.querySelectorAll('span, div, label')).find(
                    e => e.children.length === 0 && (e.textContent || '').trim() === txt && e.getBoundingClientRect().width > 0
                );
                if (el) el.click();
            }

            const firstNumInput = Array.from(root.querySelectorAll('input[type="text"], input[type="number"]')).find(
                i => i.getBoundingClientRect().width > 0
            );
            if (firstNumInput && firstNumInput.value !== String(videoPerGroup)) {
                firstNumInput.focus();
                firstNumInput.value = String(videoPerGroup);
                firstNumInput.dispatchEvent(new Event('input', {bubbles: true}));
                firstNumInput.dispatchEvent(new Event('change', {bubbles: true}));
            }

            const desired = [
                ['素材状态实时检测', '关闭'],
                ['自定义封面', '关闭'],
                ['推送至快手主页', '推送(主页展示)'],
            ];
            const radioGroups = Array.from(root.querySelectorAll('.el-radio-group'));
            for (const [labelKey, targetOpt] of desired) {
                const grp = radioGroups.find(g => {
                    const row = g.closest('.el-form-item, .form-item, .flex, div');
                    const rowParent = row ? row.parentElement : null;
                    return (
                        (row && (row.textContent || '').includes(labelKey)) ||
                        (rowParent && (rowParent.textContent || '').includes(labelKey))
                    );
                });
                if (!grp) continue;
                const btn = Array.from(grp.querySelectorAll('.el-radio-button, .el-radio')).find(
                    b => (b.textContent || '').trim() === targetOpt
                );
                if (btn && !btn.classList.contains('is-active') && !btn.classList.contains('is-checked')) {
                    btn.click();
                }
            }
            const pushShowBtn = Array.from(root.querySelectorAll('.el-radio-button, .el-radio')).find(
                b => b.getBoundingClientRect().width > 0 && (b.textContent || '').trim() === '推送(主页展示)'
            );
            if (pushShowBtn && !pushShowBtn.classList.contains('is-active') && !pushShowBtn.classList.contains('is-checked')) {
                pushShowBtn.click();
            }
        }""",
        CREATIVE_GROUP_VIDEO_COUNT,
    )


def _apply_datetimerange_once(page: Page, lib, target_start: str, target_end: str) -> None:
    start_input = lib.locator(".select-area.date-time-picker input[placeholder='开始日期']").first
    end_input = lib.locator(".select-area.date-time-picker input[placeholder='结束日期']").first
    if start_input.count() == 0 or end_input.count() == 0:
        return

    cur_start = (start_input.input_value() or "").strip()
    cur_end = (end_input.input_value() or "").strip()
    need_start = bool(target_start and cur_start != target_start)
    need_end = bool(target_end and cur_end != target_end)
    if not need_start and not need_end:
        return

    final_start = target_start if need_start else cur_start
    final_end = target_end if need_end else cur_end
    ColorLogger.info(f"首次/刷新后设置上传时间: {final_start} 至 {final_end}")

    start_input.click()
    time.sleep(0.35)
    panel_applied = page.evaluate(
        """({sFull, eFull}) => {
            const panels = Array.from(document.querySelectorAll('.el-picker-panel.el-date-range-picker')).filter(
                p => getComputedStyle(p).display !== 'none' && p.getBoundingClientRect().width > 100
            );
            if (!panels.length) return false;
            const panel = panels[panels.length - 1];
            const hdrInputs = Array.from(panel.querySelectorAll('.el-date-range-picker__time-header input'));
            function setInp(inp, val) {
                if (!inp || !val) return;
                inp.focus();
                inp.value = val;
                inp.dispatchEvent(new Event('input', {bubbles: true}));
                inp.dispatchEvent(new Event('change', {bubbles: true}));
                inp.blur();
            }
            if (hdrInputs.length >= 4) {
                const [sDate, sTime] = (sFull || '').split(' ');
                const [eDate, eTime] = (eFull || '').split(' ');
                setInp(hdrInputs[0], sDate);
                setInp(hdrInputs[1], sTime);
                setInp(hdrInputs[2], eDate);
                setInp(hdrInputs[3], eTime);
            }
            const okBtn = Array.from(panel.querySelectorAll('.el-picker-panel__footer button, button')).find(
                b => b.getBoundingClientRect().width > 0 && (b.textContent || '').replace(/\\s+/g, '') === '确定'
            );
            if (okBtn) { okBtn.click(); return true; }
            return false;
        }""",
        {"sFull": final_start, "eFull": final_end},
    )
    if not panel_applied:
        if need_start:
            start_input.fill(final_start)
        if need_end:
            end_input.fill(final_end)
        end_input.press("Enter")
    wait_list_stable(page, container=lib, timeout_ms=TIMEOUT_NORMAL_MS)


def _sync_library_filters_once(page: Page, lib, settings: AppSettings) -> None:
    """素材目录 / 上传时间 / 仅显示可投放 / 使用情况：仅在首次建计划、刷新网页或改配置时执行一次。"""
    # 清空弹窗残留已选
    lib.evaluate(
        """(root) => {
            if (/已选\\s*[1-9]\\d*/.test(root.textContent || '')) {
                const clr = Array.from(root.querySelectorAll('span, a, button')).find(
                    e => e.getBoundingClientRect().width > 0 && ['清空已选', '取消全选', '清空选择'].includes((e.textContent || '').trim())
                );
                if (clr) clr.click();
            }
        }"""
    )

    target_dirs = settings.material_dirs
    target_start = settings.resolve_upload_start()
    target_end = settings.resolve_upload_end()
    usage_target = settings.usage_status

    filter_sig = f"dirs={'|'.join(target_dirs)};start={target_start};end={target_end};usage={usage_target}"
    already_inited = page.evaluate(
        "(sig) => document.documentElement.dataset.autoclFilterSig === sig",
        filter_sig,
    )
    if already_inited:
        return

    # 1. 素材目录
    dir_text = lib.evaluate(
        """(root) => {
            const area = Array.from(root.querySelectorAll('.select-area')).find(a => (a.textContent || '').includes('素材目录'));
            if (!area) return '';
            const inp = area.querySelector('input');
            return ((area.textContent || '') + ' ' + (inp ? inp.value : '')).trim();
        }"""
    ) or ""

    if not target_dirs:
        need_sync_dirs = ("全部" not in dir_text) and (dir_text != "素材目录：")
    elif len(target_dirs) == 1:
        need_sync_dirs = not ((target_dirs[0] in dir_text) and ("+" not in dir_text))
    else:
        need_sync_dirs = not (
            target_dirs[0] in dir_text and bool(re.search(rf"\+\s*{len(target_dirs) - 1}\b", dir_text))
        )

    if need_sync_dirs:
        ColorLogger.info(f"首次/刷新后对齐素材目录 → {target_dirs or ['全部']}")
        area = lib.locator(".select-area:has-text('素材目录')").first
        area.locator(".directory-input, input").first.click()
        pop = get_top_popper(page, contains_text="专辑", timeout_ms=TIMEOUT_SHORT_MS)

        pop.evaluate(
            """(root) => {
                const clr = Array.from(root.querySelectorAll('span, button, a')).find(
                    e => e.getBoundingClientRect().width > 0 && (e.textContent || '').trim() === '清空'
                );
                if (clr) clr.click();
            }"""
        )
        time.sleep(0.3)

        if target_dirs:
            sel_inp = pop.locator("input.el-select__input").first
            for d_name in target_dirs:
                sel_inp.click()
                sel_inp.fill(d_name)
                sel_inp.press("Space")
                sel_inp.press("Backspace")
                ok = False
                for _ in range(12):
                    ok = page.evaluate(
                        """(kw) => {
                            const dds = Array.from(document.querySelectorAll('.el-select-dropdown.el-popper')).filter(
                                e => getComputedStyle(e).display !== 'none'
                            );
                            dds.sort((a, b) => (parseInt(getComputedStyle(b).zIndex, 10) || 0) - (parseInt(getComputedStyle(a).zIndex, 10) || 0));
                            for (const dd of dds) {
                                const pEl = Array.from(dd.querySelectorAll('p, span')).find(
                                    e => e.children.length === 0 && (e.textContent || '').trim() === kw
                                );
                                if (pEl) {
                                    const li = pEl.closest('li') || pEl;
                                    if (!li.classList.contains('selected')) li.click();
                                    return true;
                                }
                            }
                            return false;
                        }""",
                        d_name,
                    )
                    if ok:
                        break
                    time.sleep(0.2)
                if not ok:
                    ColorLogger.warn(f"素材目录浮层未命中目录: {d_name!r}")
                time.sleep(0.25)

        area.locator("label").first.click()
        wait_list_stable(page, container=lib, timeout_ms=TIMEOUT_NORMAL_MS)
        ColorLogger.info(f"素材目录筛选已更新: {(area.inner_text() or '').replace(chr(10), ' ').strip()}")

    # 2. 上传时间
    _apply_datetimerange_once(page, lib, target_start=target_start, target_end=target_end)

    # 3. 仅显示可投放素材
    lib.evaluate(
        """(root) => {
            const cb = Array.from(root.querySelectorAll('.el-checkbox')).find(
                c => c.getBoundingClientRect().width > 0 && (c.textContent || '').includes('仅显示可投放素材')
            );
            if (cb && !cb.classList.contains('is-checked')) cb.click();
        }"""
    )

    # 4. 使用情况
    usage_area = lib.locator(".select-area:has-text('使用情况')").first
    if usage_area.count() > 0 and usage_target and usage_target not in (usage_area.inner_text() or ""):
        usage_area.locator(".el-select").first.click()
        time.sleep(0.2)
        select_el_dropdown_option(page, usage_target, exact=True)
        usage_area.locator("label").first.click()
        wait_list_stable(page, container=lib, timeout_ms=TIMEOUT_NORMAL_MS)

    page.evaluate("(sig) => { document.documentElement.dataset.autoclFilterSig = sig; }", filter_sig)
    wait_list_stable(page, container=lib, timeout_ms=TIMEOUT_NORMAL_MS)


def _read_material_cards(lib) -> list[dict]:
    return lib.evaluate(
        """(root) => {
            const items = Array.from(root.querySelectorAll('.material-item')).filter(el => el.getBoundingClientRect().width > 0);
            return items.map((item, idx) => {
                const tagEl = item.querySelector('.material-tag');
                const nameEl = item.querySelector('.material-name');
                const cbEl = item.querySelector('i.checkbox, .mg-icon-checkbox');
                const titleAttr = nameEl ? (nameEl.getAttribute('title') || '').trim() : '';
                const innerTxt = nameEl ? (nameEl.textContent || '').trim() : '';
                const bestName = (titleAttr && !titleAttr.endsWith('...')) ? titleAttr : (innerTxt || titleAttr);
                return {
                    idx,
                    tag: tagEl ? (tagEl.textContent || '').trim() : '',
                    name: bestName,
                    hasCb: !!cbEl,
                    checked: cbEl ? !cbEl.className.includes('unchecked') : false,
                };
            });
        }"""
    )


def _execute_material_keyword_search(page: Page, lib, keyword: str) -> None:
    """在素材库执行关键词搜索，严格防空列表过渡真空期抢跑读取。"""
    before_names = lib.evaluate(
        """(root) => Array.from(root.querySelectorAll('.material-item .material-name')).map(e => (e.getAttribute('title') || e.textContent || '').trim())"""
    )

    search_box = lib.locator(".cl-search-input").first
    search_input = search_box.locator("input:not([readonly])").first
    search_input.click()
    search_input.fill("")
    search_input.fill(keyword)
    search_btn = search_box.locator("button.cl-search-input__submit").first

    def _is_mat_resp(resp) -> bool:
        url = (resp.url or "").lower()
        return resp.request.method in ("GET", "POST") and ("material" in url or "video" in url)

    try:
        with page.expect_response(_is_mat_resp, timeout=TIMEOUT_LONG_MS):
            if search_btn.count() > 0:
                search_btn.click()
            else:
                search_input.press("Enter")
    except PlaywrightTimeoutError:
        ColorLogger.warn("等待素材列表接口响应超时，回退到 DOM 变化等待")

    time.sleep(0.5)
    wait_loading_done(page, container=lib, timeout_ms=TIMEOUT_LONG_MS, initial_delay_sec=0.1)

    poll_deadline = time.monotonic() + 8.0
    empty_confirm = 0
    while time.monotonic() < poll_deadline:
        state = lib.evaluate(
            """(root) => {
                const loading = Array.from(root.querySelectorAll('.el-loading-mask')).some(
                    el => getComputedStyle(el).display !== 'none' && el.getBoundingClientRect().width > 0
                );
                const names = Array.from(root.querySelectorAll('.material-item .material-name')).map(
                    e => (e.getAttribute('title') || e.textContent || '').trim()
                );
                const totalTxt = root.querySelector('.el-pagination__total')?.textContent?.trim() || '';
                const txt = root.textContent || '';
                const hasEmptyBlock = txt.includes('暂无数据') || txt.includes('暂无素材');
                return {loading, names, totalTxt, hasEmptyBlock};
            }"""
        )
        if state["loading"]:
            empty_confirm = 0
            time.sleep(0.25)
            continue

        cur_names = state["names"]
        if len(cur_names) > 0:
            if cur_names != before_names or any(keyword in n for n in cur_names):
                break
        elif "共 0 条" in state["totalTxt"] or "共0条" in state["totalTxt"] or state["hasEmptyBlock"]:
            empty_confirm += 1
            if empty_confirm >= 3:
                break
        time.sleep(0.25)

    wait_list_stable(page, container=lib, timeout_ms=TIMEOUT_NORMAL_MS)


def step3_select_materials(page: Page, group: PairedGroup, settings: AppSettings) -> tuple[list[str], list[str], int]:
    max_mat = settings.max_materials_per_group
    usage_target = settings.usage_status
    ColorLogger.step(f"步骤 3：按剧名 `{group.drama_name}` 选取「{usage_target}」素材（最多 {max_mat} 组×1 视频）")

    page.locator("button:has-text('选择素材')").first.click()
    drawer = get_top_overlay(page, title_contains="手动选取素材")
    _ensure_material_drawer_config(drawer)

    click_button_in_container(drawer, "批量添加素材", exact_no_space=False)
    lib = get_top_overlay(page, title_contains="上传素材", timeout_ms=TIMEOUT_NORMAL_MS)
    wait_list_stable(page, container=lib)

    _sync_library_filters_once(page, lib, settings)
    _execute_material_keyword_search(page, lib, group.drama_name)
    cards_data = _read_material_cards(lib)

    # 若带标点的长剧名搜出 0 条，自动用标点前核心主干回退搜一次（仍经同源硬校验过滤）
    if not cards_data:
        parts = [p.strip() for p in re.split(r"[:：,，!！?？—\-]+", group.drama_name) if len(p.strip()) >= 4]
        if parts and parts[0] != group.drama_name:
            ColorLogger.info(f"全剧名未搜出卡片，尝试用标点前主干 `{parts[0]}` 回退搜索...")
            _execute_material_keyword_search(page, lib, parts[0])
            cards_data = _read_material_cards(lib)

    all_matched: list[dict] = []
    for card in cards_data:
        if card["tag"] != usage_target:
            continue
        stem = extract_material_stem(card["name"])
        if not is_same_drama(group.drama_name, stem, version_keyword=settings.drama_version_keyword):
            ColorLogger.info(f"过滤非同源素材: {card['name']!r} (tag={card['tag']!r}, stem={stem!r})")
            continue
        all_matched.append({**card, "stem": stem})

    total_matched = len(all_matched)
    matched_cards = all_matched[:max_mat]

    if not matched_cards:
        preview = [f"{c['name']}({c['tag']})" for c in cards_data[:5]]
        raise StepBusinessFailure(
            failed_step="选素材",
            reason=f"无{usage_target}素材",
            detail=f"剧名={group.drama_name}, 卡片总数={len(cards_data)}, 前5张={preview}",
        )

    if total_matched > max_mat:
        ColorLogger.warn(
            f"《{group.drama_name}》命中 {total_matched} 条{usage_target}同源素材（>{max_mat}），本轮选前 {max_mat} 条，成功后记入多素材清单"
        )

    for card in matched_cards:
        idx = card["idx"]
        lib.evaluate(
            """(root, targetIdx) => {
                const items = Array.from(root.querySelectorAll('.material-item')).filter(el => el.getBoundingClientRect().width > 0);
                const item = items[targetIdx];
                if (!item) return;
                item.scrollIntoView({block: 'center'});
                const cb = item.querySelector('i.checkbox, .mg-icon-checkbox');
                if (cb && cb.className.includes('unchecked')) cb.click();
            }""",
            idx,
        )
        time.sleep(0.18)

    # 校验底部 `已选素材` 计数，确保至少已勾上（Vue 异步更新 class，不重复误点取消）
    sel_txt = lib.evaluate("root => root.textContent || ''")
    if not re.search(r"已选素材[:：]\s*[1-9]\d*", sel_txt):
        ColorLogger.warn("检测到已选素材计数仍为 0，尝试用原生点击补勾首张命中卡片")
        try:
            lib.locator(".material-item").nth(matched_cards[0]["idx"]).locator("i.checkbox, .mg-icon-checkbox").first.click(timeout=3000)
            time.sleep(0.25)
        except Exception:
            pass

    selected_names = [c["name"] for c in matched_cards]
    selected_stems = [c["stem"] for c in matched_cards]
    expected_cnt = len(selected_names)
    ColorLogger.info(f"已勾选 {expected_cnt} 条{usage_target}同源素材: {selected_names}")

    click_button_in_container(lib, "提交")
    wait_overlay_closed(page, "上传素材", timeout_ms=TIMEOUT_NORMAL_MS)
    wait_loading_done(page, timeout_ms=TIMEOUT_NORMAL_MS, initial_delay_sec=0.1)

    drawer = get_top_overlay(page, title_contains="创意组数量")

    def _split_ready() -> tuple[int, int] | None:
        txt = drawer.inner_text() or ""
        mg = re.search(r"创意组数量[:：]\s*(\d+)\s*组", txt)
        mv = re.search(r"视频数量[:：]\s*(\d+)\s*个", txt)
        g_cnt = int(mg.group(1)) if mg else -1
        v_cnt = int(mv.group(1)) if mv else -1
        return (g_cnt, v_cnt) if (g_cnt == expected_cnt and v_cnt == expected_cnt) else None

    try:
        grp_cnt, _ = wait_until(_split_ready, timeout_sec=8.0, poll_sec=POLL_FAST_SEC)
    except Exception as exc:
        raise StepBusinessFailure("选素材", "抽屉拆组数量断言失败", f"期望={expected_cnt}组×1视频") from exc

    click_button_in_container(drawer, "确定")
    wait_overlay_closed(page, "手动选取素材", timeout_ms=TIMEOUT_NORMAL_MS)
    wait_until(
        lambda: f"{expected_cnt}组" in get_column_selected_text(page, "创意素材"),
        timeout_sec=8.0,
        poll_sec=POLL_FAST_SEC,
        err_msg=f"主页面创意素材未更新为 {expected_cnt}组",
    )
    ColorLogger.success(f"素材选取完成：{grp_cnt} 组 × 1 视频 ({', '.join(selected_names)})")
    return selected_names, selected_stems, total_matched

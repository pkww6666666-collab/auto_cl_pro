"""步骤 1（清空上一轮素材）与步骤 3（页面级筛选缓存 + 防真空期搜索 + 双重勾选校验）。"""

from __future__ import annotations

import re
import time

from playwright.sync_api import Locator, Page

from config import (
    AppSettings,
    CREATIVE_GROUP_VIDEO_COUNT,
    POLL_FAST_SEC,
    TIMEOUT_NORMAL_MS,
    TIMEOUT_SHORT_MS,
)
from dom_engine import (
    DomTimeoutError,
    click_button_and_wait_overlay_closed,
    click_button_in_container,
    click_column_header_button,
    get_column_selected_text,
    get_top_overlay,
    get_top_popper,
    select_el_dropdown_option,
    wait_list_stable,
    wait_loading_done,
    wait_until,
)
from grouper import PairedGroup, extract_material_stem, is_same_drama
from reporters import ColorLogger
from steps.common import StepBusinessFailure


_PROCESS_FILTER_SYNCED_SIG: str | None = None


def step1_clear_previous_materials(page: Page, snapshot: dict) -> None:
    ColorLogger.step("步骤 1：检查并清空上一轮创意素材残留")
    status = snapshot["materialStatus"]
    if "0组" in status:
        ColorLogger.info("创意素材已为 0 组，无需清空")
        return

    ColorLogger.info(f"检测到上一轮素材残留（{status}），精确点击 `创意素材` 列 [清空]")
    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 清空上一轮创意素材残留")
        try:
            click_column_header_button(page, "创意素材", "清空")
            wait_until(
                lambda: "0组" in get_column_selected_text(page, "创意素材"),
                timeout_sec=3.5,
                err_msg="点击清空后创意素材未归零",
            )
            ColorLogger.success("创意素材已清空归零（已选：0组）")
            return
        except DomTimeoutError:
            continue
    raise StepBusinessFailure("步骤1-清空素材", "点击清空后创意素材未归零", f"当前={get_column_selected_text(page, '创意素材')}")


def _ensure_material_drawer_config(drawer, max_retries: int = 3) -> None:
    for attempt in range(1, max_retries + 1):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/{max_retries}] 核对并设置选素材抽屉基础配置")
        check = drawer.evaluate(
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
                    firstNumInput.blur();
                }

                const desired = [
                    ['素材状态实时检测', '关闭'],
                    ['自定义封面', '关闭'],
                    ['推送至快手主页', '推送(主页展示)'],
                ];
                const radioGroups = Array.from(root.querySelectorAll('.el-radio-group'));
                let allRadiosOk = true;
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
                    if (btn && !btn.classList.contains('is-active') && !btn.classList.contains('is-checked')) {
                        allRadiosOk = false;
                    }
                }
                const pushShowBtn = Array.from(root.querySelectorAll('.el-radio-button, .el-radio')).find(
                    b => b.getBoundingClientRect().width > 0 && (b.textContent || '').trim() === '推送(主页展示)'
                );
                if (pushShowBtn && !pushShowBtn.classList.contains('is-active') && !pushShowBtn.classList.contains('is-checked')) {
                    pushShowBtn.click();
                }
                const numOk = !firstNumInput || String(firstNumInput.value).trim() === String(videoPerGroup);
                return {numOk, allRadiosOk};
            }""",
            CREATIVE_GROUP_VIDEO_COUNT,
        )
        if check.get("numOk") and check.get("allRadiosOk"):
            return
        time.sleep(0.18)
    ColorLogger.warn("选素材抽屉部分单选配置未全部回读确认，将继续由后续拆组数量断言兜底校验")


def _apply_datetimerange_once(page: Page, lib, target_start: str, target_end: str, max_retries: int = 3) -> None:
    start_input = lib.locator(".select-area.date-time-picker input[placeholder='开始日期']").first
    end_input = lib.locator(".select-area.date-time-picker input[placeholder='结束日期']").first
    if start_input.count() == 0 or end_input.count() == 0:
        return

    for attempt in range(1, max_retries + 1):
        cur_start = (start_input.input_value() or "").strip()
        cur_end = (end_input.input_value() or "").strip()
        need_start = bool(target_start and cur_start != target_start)
        need_end = bool(target_end and cur_end != target_end)
        if not need_start and not need_end:
            return

        final_start = target_start if need_start else cur_start
        final_end = target_end if need_end else cur_end
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/{max_retries}] 设置素材上传时间: {final_start} 至 {final_end}")
        else:
            ColorLogger.info(f"首次/刷新后设置上传时间: {final_start} 至 {final_end}")

        start_input.click(timeout=2_500)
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

        after_start = (start_input.input_value() or "").strip()
        after_end = (end_input.input_value() or "").strip()
        if (not target_start or after_start == target_start) and (not target_end or after_end == target_end):
            return

    raise StepBusinessFailure(
        failed_step="选素材",
        reason="设置素材上传时间失败",
        detail=f"期望={target_start} 至 {target_end}, 实际={(start_input.input_value() or '').strip()} 至 {(end_input.input_value() or '').strip()}",
    )


def _sync_library_filters_once(page: Page, lib, settings: AppSettings) -> None:
    """素材目录 / 上传时间 / 仅显示可投放 / 使用情况：本进程首组必核对真实 DOM，已对齐后同批次免重复操作。"""
    global _PROCESS_FILTER_SYNCED_SIG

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
    already_inited_dom = bool(
        page.evaluate(
            "(sig) => document.documentElement.dataset.autoclFilterSig === sig",
            filter_sig,
        )
    )
    # 仅当「本进程已核对过且 DOM 标记一致」时直接快速跳过；新启动/续跑首组强制核对真实 DOM 筛选值
    if _PROCESS_FILTER_SYNCED_SIG == filter_sig and already_inited_dom:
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
                    raise StepBusinessFailure("选素材", "素材目录筛选未命中", f"未在目录浮层中找到目录: {d_name!r}")
                time.sleep(0.25)

        area.locator("label").first.click()
        wait_list_stable(page, container=lib, timeout_ms=TIMEOUT_NORMAL_MS)
        ColorLogger.info(f"素材目录筛选已更新: {(area.inner_text() or '').replace(chr(10), ' ').strip()}")

    # 2. 上传时间
    _apply_datetimerange_once(page, lib, target_start=target_start, target_end=target_end)

    # 3. 仅显示可投放素材（校验已勾选）
    for attempt in range(1, 4):
        cb_ok = bool(
            lib.evaluate(
                """(root) => {
                    const cb = Array.from(root.querySelectorAll('.el-checkbox')).find(
                        c => c.getBoundingClientRect().width > 0 && (c.textContent || '').includes('仅显示可投放素材')
                    );
                    if (!cb) return true;
                    if (!cb.classList.contains('is-checked')) cb.click();
                    return cb.classList.contains('is-checked');
                }"""
            )
        )
        if cb_ok:
            break
        time.sleep(0.15)

    # 4. 使用情况（校验已选中）
    usage_area = lib.locator(".select-area:has-text('使用情况')").first
    if usage_area.count() > 0 and usage_target:
        for attempt in range(1, 4):
            if usage_target in (usage_area.inner_text() or ""):
                break
            if attempt > 1:
                ColorLogger.warn(f"[重试 {attempt}/3] 切换素材使用情况 → {usage_target!r}")
            usage_area.locator(".el-select").first.click()
            time.sleep(0.2)
            select_el_dropdown_option(page, usage_target, exact=True)
            usage_area.locator("label").first.click()
            wait_list_stable(page, container=lib, timeout_ms=TIMEOUT_NORMAL_MS)

    # 所有筛选均核对通过后，才写入进程级与 DOM 级缓存标记
    page.evaluate("(sig) => { document.documentElement.dataset.autoclFilterSig = sig; }", filter_sig)
    _PROCESS_FILTER_SYNCED_SIG = filter_sig
    wait_list_stable(page, container=lib, timeout_ms=TIMEOUT_NORMAL_MS)


def _read_material_cards(lib) -> list[dict]:
    return lib.evaluate(
        """(root) => {
            const items = Array.from(root.querySelectorAll('.material-item')).filter(el => {
                const cs = getComputedStyle(el);
                const r = el.getBoundingClientRect();
                return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
            });
            return items.map((item, idx) => {
                const tagEl = item.querySelector('.material-tag');
                const nameEl = item.querySelector('.material-name');
                const cbEl = item.querySelector('i.checkbox, .mg-icon-checkbox');
                const titleAttr = nameEl ? (nameEl.getAttribute('title') || '').trim() : '';
                const innerTxt = nameEl ? (nameEl.textContent || '').trim() : '';
                const bestName = (titleAttr && !titleAttr.endsWith('...')) ? titleAttr : (innerTxt || titleAttr);
                const cls = cbEl && typeof cbEl.className === 'string' ? cbEl.className : '';
                return {
                    idx,
                    tag: tagEl ? (tagEl.textContent || '').trim() : '',
                    name: bestName,
                    hasCb: !!cbEl,
                    checked: cbEl ? !cls.includes('unchecked') : false,
                };
            });
        }"""
    )


def _locate_material_search_input(lib: Locator) -> Locator | None:
    """定位 .cl-search-input 内的搜索输入框，显式排除左侧 .el-select 子树与只读/隐藏节点。"""
    found = lib.evaluate(
        """(root) => {
            root.querySelectorAll('[data-autocl-search-input]').forEach(el => el.removeAttribute('data-autocl-search-input'));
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
            inputs[0].setAttribute('data-autocl-search-input', '1');
            return true;
        }"""
    )
    if not found:
        return None
    return lib.locator('input[data-autocl-search-input="1"]').first


def _fill_material_search_keyword(lib: Locator, keyword: str, max_retries: int = 3) -> Locator:
    """输入剧名并回读校验 input_value 严格等于剧名；被重渲染冲掉时自动清空重填，最多重试 3 次。"""
    last_val: str | None = None
    for attempt in range(1, max_retries + 1):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/{max_retries}] 输入剧名搜索词: {keyword!r}")

        search_input = _locate_material_search_input(lib)
        if search_input is None:
            ColorLogger.warn("未定位到素材搜索输入框（已排除 .el-select 子树）")
            time.sleep(0.25)
            continue

        try:
            # 优先点掉右侧 .el-input__clear 清空图标（同样排除 .el-select 内部）
            lib.evaluate(
                """(root) => {
                    const box = root.querySelector('.cl-search-input');
                    if (!box) return;
                    const clears = Array.from(box.querySelectorAll('.el-input__clear')).filter(el => {
                        if (el.closest('.el-select')) return false;
                        const cs = getComputedStyle(el);
                        const r = el.getBoundingClientRect();
                        return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
                    });
                    if (clears.length) clears[0].click();
                }"""
            )
            search_input.click(timeout=2_500)
            search_input.press("Control+a")
            search_input.press("Backspace")
            search_input.fill(keyword)
            time.sleep(0.15)
            last_val = search_input.input_value()
            if last_val == keyword:
                return search_input
            ColorLogger.warn(f"输入剧名回读校验不一致: 期望={keyword!r}, 实际={last_val!r}")
        except Exception as exc:
            ColorLogger.warn(f"输入剧名过程异常: {exc}")
        time.sleep(0.2)

    raise StepBusinessFailure(
        failed_step="选素材",
        reason="输入剧名失败",
        detail=f"重试 {max_retries} 次后搜索框值仍不等于 {keyword!r}（当前={last_val!r}）",
    )


def _ensure_search_input_value(lib: Locator, keyword: str) -> Locator:
    """搜索点击前联动校验输入框内容未被 Vue 重渲染冲掉；若不一致则立即重填。"""
    search_input = _locate_material_search_input(lib)
    if search_input is not None:
        try:
            if search_input.input_value() == keyword:
                return search_input
        except Exception:
            pass
    return _fill_material_search_keyword(lib, keyword, max_retries=3)


def _capture_material_list_snapshot(lib: Locator) -> dict:
    """采集当前可见素材列表快照：卡片指纹(name|tag|upload_time)、名称列表、分页 total 文本、卡片数与 loading 状态。"""
    return lib.evaluate(
        """(root) => {
            const loading = Array.from(root.querySelectorAll('.el-loading-mask')).some(el => {
                const cs = getComputedStyle(el);
                const r = el.getBoundingClientRect();
                return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
            });
            const items = Array.from(root.querySelectorAll('.material-item')).filter(el => {
                const cs = getComputedStyle(el);
                const r = el.getBoundingClientRect();
                return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
            });
            const names = [];
            const fingerprints = [];
            for (const item of items) {
                const nameEl = item.querySelector('.material-name');
                const tagEl = item.querySelector('.material-tag');
                const timeEl = item.querySelector('.upload-time, .material-time, .create-time, .time');
                const titleAttr = nameEl ? (nameEl.getAttribute('title') || '').trim() : '';
                const innerTxt = nameEl ? (nameEl.textContent || '').trim() : '';
                const bestName = (titleAttr && !titleAttr.endsWith('...')) ? titleAttr : (innerTxt || titleAttr);
                const tag = tagEl ? (tagEl.textContent || '').trim() : '';
                let uploadTime = timeEl ? (timeEl.textContent || '').trim() : '';
                if (!uploadTime) {
                    const m = (item.textContent || '').match(/\\d{4}-\\d{2}-\\d{2}(?:\\s+\\d{2}:\\d{2}(?::\\d{2})?)?/);
                    uploadTime = m ? m[0] : '';
                }
                names.push(bestName);
                fingerprints.push(`${bestName}|${tag}|${uploadTime}`);
            }
            const totalTxt = root.querySelector('.el-pagination__total')?.textContent?.trim() || '';
            const txt = root.textContent || '';
            const hasEmptyBlock = txt.includes('暂无数据') || txt.includes('暂无素材');
            return {
                loading,
                names,
                fingerprints,
                totalTxt,
                cardCount: items.length,
                hasEmptyBlock,
            };
        }"""
    )


def _execute_material_keyword_search(page: Page, lib: Locator, keyword: str, max_retries: int = 3) -> None:
    """在素材库执行关键词搜索：基准快照 + 递进触发 + 非阻塞响应观察 + 严格刷新校验，失败重试上限 3 次。"""
    base_snap = _capture_material_list_snapshot(lib)
    base_fingerprints = base_snap["fingerprints"]
    base_total_txt = base_snap["totalTxt"]
    base_card_count = base_snap["cardCount"]

    _fill_material_search_keyword(lib, keyword, max_retries=3)

    api_hits: list[str] = []

    def _on_response(resp) -> None:
        try:
            req = resp.request
            if req.method not in ("GET", "POST"):
                return
            if req.resource_type not in ("xhr", "fetch"):
                return
            url = (resp.url or "").lower()
            if "material" in url or "video" in url:
                api_hits.append(url)
        except Exception:
            pass

    page.on("response", _on_response)
    try:
        for attempt in range(1, max_retries + 1):
            if attempt > 1:
                ColorLogger.warn(f"[重试 {attempt}/{max_retries}] 触发素材搜索并校验列表刷新: {keyword!r}")

            # 每次点击前联动校验输入框剧名没被 Vue 重渲染冲掉
            search_input = _ensure_search_input_value(lib, keyword)
            search_box = lib.locator(".cl-search-input").first
            search_btn = search_box.locator("button.cl-search-input__submit").first
            has_btn = search_btn.count() > 0

            api_hits.clear()

            # 递进触发策略：第1次原生点击 → 第2次 focus+Enter+原生点击 → 第3次原生点击+JS click 兜底
            if attempt == 1:
                try:
                    if has_btn:
                        search_btn.click(timeout=3_000)
                    else:
                        search_input.press("Enter")
                except Exception as exc:
                    ColorLogger.warn(f"第 1 次触发搜索异常: {exc}")
            elif attempt == 2:
                try:
                    search_input.focus()
                    search_input.press("Enter")
                except Exception:
                    pass
                if has_btn:
                    try:
                        search_btn.click(timeout=3_000)
                    except Exception as exc:
                        ColorLogger.warn(f"第 2 次原生点击搜索按钮异常: {exc}")
            else:
                if has_btn:
                    try:
                        search_btn.click(timeout=2_500)
                    except Exception:
                        pass
                    try:
                        lib.evaluate(
                            """(root) => {
                                const btn = root.querySelector('.cl-search-input button.cl-search-input__submit');
                                if (btn && !btn.disabled) btn.click();
                            }"""
                        )
                    except Exception as exc:
                        ColorLogger.warn(f"第 3 次 JS 兜底点击搜索按钮异常: {exc}")
                else:
                    try:
                        search_input.focus()
                        search_input.press("Enter")
                    except Exception as exc:
                        ColorLogger.warn(f"第 3 次回车触发搜索异常: {exc}")

            # 单次轮询上限 6s，严格验证列表确实刷新（彻底移除 any(keyword in n) 单独放行）
            poll_deadline = time.monotonic() + 6.0
            saw_loading = False
            empty_confirm = 0
            same_list_confirm = 0
            refreshed = False

            while time.monotonic() < poll_deadline:
                state = _capture_material_list_snapshot(lib)
                if state["loading"]:
                    saw_loading = True
                    empty_confirm = 0
                    same_list_confirm = 0
                    time.sleep(0.2)
                    continue

                saw_api = len(api_hits) > 0
                cur_fps = state["fingerprints"]
                cur_names = state["names"]
                cur_total = state["totalTxt"]
                cur_cnt = state["cardCount"]
                list_changed = (cur_fps != base_fingerprints) or (cur_total != base_total_txt)
                is_empty_indicator = (
                    "共 0 条" in cur_total or "共0条" in cur_total or state["hasEmptyBlock"]
                )

                if cur_cnt > 0:
                    empty_confirm = 0
                    if list_changed:
                        refreshed = True
                        break
                    # 极端同列表兜底：确有接口响应或 loading 且卡片含关键词（连续 2 次无 loading 确认 DOM 已稳定）
                    if (saw_api or saw_loading) and any(keyword in n for n in cur_names):
                        same_list_confirm += 1
                        if same_list_confirm >= 2:
                            refreshed = True
                            break
                    else:
                        same_list_confirm = 0
                elif is_empty_indicator:
                    same_list_confirm = 0
                    # 原先非空变空，或原先为空且确有接口/loading 响应，连续 3 次采样确认无结果
                    if base_card_count > 0 or saw_api or saw_loading:
                        empty_confirm += 1
                        if empty_confirm >= 3:
                            refreshed = True
                            break
                else:
                    empty_confirm = 0
                    same_list_confirm = 0

                time.sleep(0.22)

            if refreshed:
                wait_list_stable(page, container=lib, timeout_ms=TIMEOUT_NORMAL_MS)
                return

            ColorLogger.warn(
                f"素材搜索第 {attempt}/{max_retries} 次未确认列表刷新"
                f"（saw_loading={saw_loading}, api_hits={len(api_hits)}）"
            )
    finally:
        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass

    raise StepBusinessFailure(
        failed_step="选素材",
        reason="素材搜索未生效",
        detail=f"剧名={keyword!r}，重试 {max_retries} 次后列表未确认刷新",
    )


def _read_selected_material_count(lib: Locator) -> int:
    """解析素材库底部「已选素材：X/500」计数。"""
    txt = lib.evaluate("root => root.textContent || ''") or ""
    m = re.search(r"已选素材[:：]\s*(\d+)(?:\s*/\s*\d+)?", txt)
    if m:
        return int(m.group(1))
    m2 = re.search(r"已选[:：]?\s*(\d+)\s*(?:/\s*\d+|个|条)", txt)
    return int(m2.group(1)) if m2 else 0


def _click_material_card_checkbox(lib: Locator, target_idx: int) -> bool:
    """按可见 .material-item 下标勾选复选框（已勾选则跳过防取消，优先 Playwright 原生点击，JS click 兜底）。"""
    status = lib.evaluate(
        """(root, idx) => {
            root.querySelectorAll('[data-autocl-target-cb]').forEach(el => el.removeAttribute('data-autocl-target-cb'));
            const items = Array.from(root.querySelectorAll('.material-item')).filter(el => {
                const cs = getComputedStyle(el);
                const r = el.getBoundingClientRect();
                return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
            });
            const item = items[idx];
            if (!item) return 'missing';
            item.scrollIntoView({block: 'center'});
            const cb = item.querySelector('i.checkbox, .mg-icon-checkbox');
            if (!cb) return 'no_cb';
            const cls = typeof cb.className === 'string' ? cb.className : '';
            if (!cls.includes('unchecked')) return 'already_checked';
            cb.setAttribute('data-autocl-target-cb', '1');
            return 'marked';
        }""",
        target_idx,
    )
    if status == "already_checked":
        return True
    if status != "marked":
        return False

    cb_loc = lib.locator('[data-autocl-target-cb="1"]').first
    try:
        cb_loc.click(timeout=2_500)
        return True
    except Exception:
        return bool(
            lib.evaluate(
                """(root) => {
                    const cb = root.querySelector('[data-autocl-target-cb="1"]');
                    if (!cb) return false;
                    const cls = typeof cb.className === 'string' ? cb.className : '';
                    if (cls.includes('unchecked')) cb.click();
                    return true;
                }"""
            )
        )


def _select_matched_material_cards(lib: Locator, matched_cards: list[dict], max_retries: int = 3) -> None:
    """逐张勾选目标素材并严格校验已选计数等于期望条数，不足则逐张补勾未勾中卡片，最多重试 3 轮。"""
    expected_cnt = len(matched_cards)
    cur_cnt = 0

    for attempt in range(1, max_retries + 1):
        if attempt > 1:
            ColorLogger.warn(
                f"[重试 {attempt}/{max_retries}] 补勾未选中的目标素材（当前已选={cur_cnt}/{expected_cnt}）"
            )

        for card in matched_cards:
            _click_material_card_checkbox(lib, card["idx"])
            time.sleep(0.18)

        check_deadline = time.monotonic() + 1.5
        while time.monotonic() < check_deadline:
            cur_cnt = _read_selected_material_count(lib)
            if cur_cnt == expected_cnt:
                return
            time.sleep(0.15)

        ColorLogger.warn(f"素材勾选第 {attempt}/{max_retries} 轮后计数不符: 实际={cur_cnt}, 期望={expected_cnt}")

    raise StepBusinessFailure(
        failed_step="选素材",
        reason="勾选素材数量不足",
        detail=f"期望勾选 {expected_cnt} 条，重试 {max_retries} 轮后实际已选 {cur_cnt} 条",
    )


def step3_select_materials(page: Page, group: PairedGroup, settings: AppSettings) -> tuple[list[str], list[str], int]:
    max_mat = settings.max_materials_per_group
    usage_target = settings.usage_status
    ColorLogger.step(f"步骤 3：按剧名 `{group.drama_name}` 选取「{usage_target}」素材（最多 {max_mat} 组×1 视频）")

    page.locator("button:has-text('选择素材')").first.click()
    drawer = get_top_overlay(page, title_contains="手动选取素材")
    _ensure_material_drawer_config(drawer)

    lib = None
    for attempt in range(1, 4):
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/3] 点击批量添加素材打开素材库")
            drawer = get_top_overlay(page, title_contains="手动选取素材", timeout_ms=TIMEOUT_SHORT_MS)
        try:
            click_button_in_container(drawer, "批量添加素材", exact_no_space=False, timeout_ms=TIMEOUT_SHORT_MS)
            lib = get_top_overlay(page, title_contains="上传素材", timeout_ms=TIMEOUT_SHORT_MS)
            break
        except DomTimeoutError:
            if attempt == 3:
                raise StepBusinessFailure("选素材", "打开素材库弹窗失败", "点击批量添加素材重试 3 次后未弹出素材库")
    assert lib is not None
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

    _select_matched_material_cards(lib, matched_cards, max_retries=3)

    selected_names = [c["name"] for c in matched_cards]
    selected_stems = [c["stem"] for c in matched_cards]
    expected_cnt = len(selected_names)
    ColorLogger.info(f"已勾选 {expected_cnt} 条{usage_target}同源素材: {selected_names}")

    try:
        click_button_and_wait_overlay_closed(
            page,
            overlay_title_contains="上传素材",
            btn_text="提交",
            exact_no_space=True,
            max_retries=3,
            close_timeout_ms=4_000,
            action_label="提交已选素材并关闭素材库弹窗",
        )
    except DomTimeoutError as exc:
        raise StepBusinessFailure("选素材", "提交素材弹窗未关闭", str(exc)) from exc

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

    try:
        click_button_and_wait_overlay_closed(
            page,
            overlay_title_contains="手动选取素材",
            btn_text="确定",
            exact_no_space=True,
            max_retries=3,
            close_timeout_ms=4_000,
            action_label="确定素材配置并关闭选素材抽屉",
        )
    except DomTimeoutError as exc:
        raise StepBusinessFailure("选素材", "确定选素材抽屉未关闭", str(exc)) from exc

    try:
        wait_until(
            lambda: f"{expected_cnt}组" in get_column_selected_text(page, "创意素材"),
            timeout_sec=8.0,
            poll_sec=POLL_FAST_SEC,
            err_msg=f"主页面创意素材未更新为 {expected_cnt}组",
        )
    except DomTimeoutError as exc:
        raise StepBusinessFailure("选素材", "主页面创意素材状态未更新", str(exc)) from exc

    ColorLogger.success(f"素材选取完成：{grp_cnt} 组 × 1 视频 ({', '.join(selected_names)})")
    return selected_names, selected_stems, total_matched

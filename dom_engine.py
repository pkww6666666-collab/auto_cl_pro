"""高性能创量 DOM 引擎：双轨顶层作用域、响应式等待、零重排指纹与单次主页面快照。"""

from __future__ import annotations

import re
import time
from typing import Callable, Optional, TypeVar

from playwright.sync_api import Locator, Page

from config import (
    LIST_STABLE_WAIT_SEC,
    OVERLAY_CLOSE_MAX_ROUNDS,
    POLL_FAST_SEC,
    POLL_NORMAL_SEC,
    TIMEOUT_NORMAL_MS,
)
from reporters import ColorLogger

T = TypeVar("T")

OVERLAY_SELECTORS = (
    ".el-message-box__wrapper, "
    ".el-dialog__wrapper, "
    ".el-drawer__wrapper, "
    ".cldrawer-dialog.ks-program-material-dialog, "
    ".cldrawer-dialog"
)

POPPER_SELECTORS = (
    ".el-select-dropdown.el-popper, "
    ".el-popover.el-popper, "
    ".el-cascader__dropdown"
)


class DomTimeoutError(TimeoutError):
    """顶层作用域或元素状态等待超时异常。"""


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def wait_until(
    predicate: Callable[[], T],
    timeout_sec: float,
    poll_sec: float = POLL_FAST_SEC,
    err_msg: str = "等待条件达成超时",
) -> T:
    """通用响应式等待引擎：条件一旦返回真值立即返回，慢网时持续等待至 timeout_sec。"""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        res = predicate()
        if res:
            return res
        time.sleep(poll_sec)
    raise DomTimeoutError(err_msg)


def get_top_overlay(
    page: Page,
    title_contains: Optional[str] = None,
    timeout_ms: int = TIMEOUT_NORMAL_MS,
) -> Locator:
    """获取当前页面可见且计算样式 z-index 最高的模态框/抽屉（零全树 `*` 遍历重排）。"""
    deadline = time.monotonic() + timeout_ms / 1000.0
    last_titles: list[str] = []

    while time.monotonic() < deadline:
        found = page.evaluate(
            """({overlaySel, titleContains}) => {
                document.querySelectorAll('[data-autocl-top]').forEach(el => el.removeAttribute('data-autocl-top'));
                const nodes = Array.from(document.querySelectorAll(overlaySel));
                const candidates = [];

                for (const el of nodes) {
                    const cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') continue;

                    const r = el.getBoundingClientRect();
                    let isVis = r.width > 80 && r.height > 80;
                    let z = parseInt(cs.zIndex, 10);
                    if (isNaN(z)) z = 0;

                    if (el.classList.contains('cldrawer-dialog')) {
                        // 仅检查直接按钮或遮罩，不遍历全树 '*' 避免强制同步重排
                        const hasVisBtn = Array.from(el.querySelectorAll('button')).some(b => b.getBoundingClientRect().width > 0);
                        if (!hasVisBtn) continue;
                        isVis = true;
                        if (z === 0) z = 1500;
                    }
                    if (!isVis) continue;

                    const titleEl = el.querySelector('.el-dialog__title, .el-drawer__header, .el-message-box__title');
                    const title = titleEl ? (titleEl.textContent || '').trim() : '';
                    const fullText = (el.textContent || '').trim();
                    candidates.push({el, z, title, fullText});
                }

                candidates.sort((a, b) => b.z - a.z);
                const titles = candidates.map(c => c.title || c.fullText.replace(/\\s+/g, ' ').slice(0, 50));
                const chosen = titleContains
                    ? candidates.find(c => c.title.includes(titleContains) || c.fullText.includes(titleContains))
                    : (candidates[0] || null);

                if (chosen) {
                    chosen.el.setAttribute('data-autocl-top', '1');
                    return {ok: true, title: chosen.title, z: chosen.z, titles};
                }
                return {ok: false, titles};
            }""",
            {"overlaySel": OVERLAY_SELECTORS, "titleContains": title_contains},
        )
        last_titles = found.get("titles") or []
        if found.get("ok"):
            return page.locator('[data-autocl-top="1"]').first
        time.sleep(POLL_FAST_SEC)

    raise DomTimeoutError(f"等待顶层弹窗/抽屉超时（title_contains={title_contains!r}，当前可见层={last_titles}）")


def get_top_popper(
    page: Page,
    contains_text: Optional[str] = None,
    timeout_ms: int = TIMEOUT_NORMAL_MS,
) -> Locator:
    """在 <body> 下获取当前可见且 z-index 最高的 .el-select-dropdown / .el-popover / .el-cascader__dropdown。"""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        found = page.evaluate(
            """({popperSel, containsText}) => {
                document.querySelectorAll('[data-autocl-popper]').forEach(el => el.removeAttribute('data-autocl-popper'));
                const vis = [];
                for (const el of document.querySelectorAll(popperSel)) {
                    const cs = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    if (cs.display === 'none' || cs.visibility === 'hidden' || r.width < 10 || r.height < 10) continue;
                    vis.push({el, z: parseInt(cs.zIndex, 10) || 0, txt: (el.textContent || '').trim()});
                }
                vis.sort((a, b) => b.z - a.z);
                const chosen = containsText ? vis.find(v => v.txt.includes(containsText)) : (vis[0] || null);
                if (chosen) {
                    chosen.el.setAttribute('data-autocl-popper', '1');
                    return {ok: true, z: chosen.z};
                }
                return {ok: false};
            }""",
            {"popperSel": POPPER_SELECTORS, "containsText": contains_text},
        )
        if found.get("ok"):
            return page.locator('[data-autocl-popper="1"]').first
        time.sleep(POLL_FAST_SEC)

    raise DomTimeoutError(f"等待顶层浮层 popper 超时（contains_text={contains_text!r}）")


def click_button_in_container(
    container: Locator,
    text: str,
    exact_no_space: bool = True,
    timeout_ms: int = TIMEOUT_NORMAL_MS,
    prefer_native: bool = True,
) -> None:
    """在指定顶层容器内点击按钮（自动兼容 `取 消`/`确 定` 中间空格；优先原生点击，JS click 兜底）。"""
    target_norm = _norm_text(text)
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        marked = container.evaluate(
            """(root, {targetNorm, exact}) => {
                root.querySelectorAll('[data-autocl-btn]').forEach(el => el.removeAttribute('data-autocl-btn'));
                const btns = Array.from(root.querySelectorAll('button')).filter(b => {
                    const r = b.getBoundingClientRect();
                    const cs = getComputedStyle(b);
                    return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden' && !b.disabled && !b.classList.contains('is-disabled');
                });
                const match = btns.find(b => {
                    const t = (b.textContent || '').replace(/\\s+/g, '');
                    return exact ? t === targetNorm : t.includes(targetNorm);
                });
                if (match) {
                    match.scrollIntoView({block: 'center'});
                    match.setAttribute('data-autocl-btn', '1');
                    return true;
                }
                return false;
            }""",
            {"targetNorm": target_norm, "exact": exact_no_space},
        )
        if marked:
            if prefer_native:
                rem_ms = max(500, min(2500, int((deadline - time.monotonic()) * 1000)))
                try:
                    container.locator('button[data-autocl-btn="1"]').first.click(timeout=rem_ms)
                    return
                except Exception:
                    pass
            js_clicked = container.evaluate(
                """(root) => {
                    const btn = root.querySelector('button[data-autocl-btn="1"]');
                    if (!btn || btn.disabled || btn.classList.contains('is-disabled')) return false;
                    btn.click();
                    return true;
                }"""
            )
            if js_clicked:
                return
        time.sleep(POLL_FAST_SEC)
    raise DomTimeoutError(f"在顶层容器内未找到可点击按钮: {text!r}")


def is_overlay_open(page: Page, title_contains: str) -> bool:
    """检查指定弹窗或抽屉当前是否仍处于可见打开状态。"""
    return bool(
        page.evaluate(
            """({overlaySel, titleContains}) => {
                return Array.from(document.querySelectorAll(overlaySel)).some(el => {
                    const cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') return false;
                    const r = el.getBoundingClientRect();
                    let vis = r.width > 80 && r.height > 80;
                    if (el.classList.contains('cldrawer-dialog')) {
                        vis = Array.from(el.querySelectorAll('button')).some(b => b.getBoundingClientRect().width > 0);
                    }
                    return vis && (el.textContent || '').includes(titleContains);
                });
            }""",
            {"overlaySel": OVERLAY_SELECTORS, "titleContains": title_contains},
        )
    )


def wait_overlay_closed(
    page: Page,
    title_contains: str,
    timeout_ms: int = TIMEOUT_NORMAL_MS,
) -> None:
    """显式等待指定弹窗或抽屉完全关闭消失。"""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        if not is_overlay_open(page, title_contains):
            return
        time.sleep(POLL_FAST_SEC)
    raise DomTimeoutError(f"等待弹窗/抽屉关闭超时: {title_contains!r}")


def click_button_and_wait_overlay_closed(
    page: Page,
    overlay_title_contains: str,
    btn_text: str,
    exact_no_space: bool = True,
    max_retries: int = 3,
    close_timeout_ms: int = 4_000,
    action_label: Optional[str] = None,
) -> None:
    """点击弹窗/抽屉内按钮并验证其真正关闭；未关闭则重新定位并重试（原生点击优先，JS click 兜底）。"""
    label = action_label or f"点击 `{btn_text}` 关闭 `{overlay_title_contains}`"
    last_err: Optional[Exception] = None

    for attempt in range(1, max_retries + 1):
        if not is_overlay_open(page, overlay_title_contains):
            return
        if attempt > 1:
            ColorLogger.warn(f"[重试 {attempt}/{max_retries}] {label}")

        try:
            overlay = get_top_overlay(page, title_contains=overlay_title_contains, timeout_ms=3_000)
            click_button_in_container(
                overlay,
                btn_text,
                exact_no_space=exact_no_space,
                timeout_ms=3_000,
                prefer_native=True,
            )
            if attempt == max_retries:
                # 最后一次若原生点击被遮罩/动画吞掉，短等后补一次 JS click 兜底
                time.sleep(0.4)
                if is_overlay_open(page, overlay_title_contains):
                    try:
                        overlay = get_top_overlay(page, title_contains=overlay_title_contains, timeout_ms=1_500)
                        click_button_in_container(
                            overlay,
                            btn_text,
                            exact_no_space=exact_no_space,
                            timeout_ms=1_500,
                            prefer_native=False,
                        )
                    except Exception:
                        pass

            wait_overlay_closed(page, overlay_title_contains, timeout_ms=close_timeout_ms)
            return
        except Exception as exc:
            last_err = exc
            if not is_overlay_open(page, overlay_title_contains):
                return

    raise DomTimeoutError(f"{label}失败（已重试 {max_retries} 次）: {last_err}")


def wait_loading_done(
    page: Page,
    container: Optional[Locator] = None,
    timeout_ms: int = TIMEOUT_NORMAL_MS,
    initial_delay_sec: float = 0.18,
) -> None:
    """等待页面或指定容器内所有可见 .el-loading-mask 消失。"""
    if initial_delay_sec > 0:
        time.sleep(initial_delay_sec)

    deadline = time.monotonic() + timeout_ms / 1000.0
    js = """(root) => Array.from((root || document).querySelectorAll('.el-loading-mask')).some(el => {
        const cs = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
    })"""
    while time.monotonic() < deadline:
        try:
            has_loading = container.evaluate(js) if container is not None else page.evaluate(f"() => ({js})(document)")
        except Exception:
            has_loading = False
        if not has_loading:
            return
        time.sleep(POLL_NORMAL_SEC)
    raise DomTimeoutError("等待 .el-loading-mask 加载完成超时")


def wait_list_stable(
    page: Page,
    container: Optional[Locator] = None,
    timeout_ms: int = TIMEOUT_NORMAL_MS,
    stable_sec: float = LIST_STABLE_WAIT_SEC,
) -> None:
    """轻量指纹稳定等待（不读全页 innerText，仅采样列表项数 + 首尾项文本 + 分页总数）。"""
    wait_loading_done(page, container=container, timeout_ms=timeout_ms)
    last_sig = None
    stable_since = time.monotonic()
    deadline = time.monotonic() + timeout_ms / 1000.0

    sig_js = """(el) => {
        const root = el || document;
        const items = root.querySelectorAll('.material-item, tbody tr, .list-checkbox-container .list > div');
        const first = items.length ? (items[0].textContent || '').trim().slice(0, 60) : '';
        const last = items.length > 1 ? (items[items.length - 1].textContent || '').trim().slice(0, 60) : '';
        const tot = root.querySelector('.el-pagination__total')?.textContent?.trim() || '';
        return `${items.length}|${tot}|${first}|${last}`;
    }"""

    while time.monotonic() < deadline:
        try:
            sig = container.evaluate(sig_js) if container is not None else page.evaluate(f"() => ({sig_js})(document)")
        except Exception:
            sig = ""
        if sig == last_sig:
            if time.monotonic() - stable_since >= stable_sec:
                return
        else:
            last_sig = sig
            stable_since = time.monotonic()
        time.sleep(POLL_FAST_SEC)


def select_el_dropdown_option(
    page: Page,
    option_text: str,
    exact: bool = True,
    timeout_ms: int = TIMEOUT_NORMAL_MS,
) -> None:
    """在 <body> 下最高 z-index 可见 .el-select-dropdown.el-popper 中点击指定选项。"""
    popper = get_top_popper(page, timeout_ms=timeout_ms)
    target = option_text.strip()
    clicked = popper.evaluate(
        """(root, {target, exact}) => {
            const items = Array.from(root.querySelectorAll('.el-select-dropdown__item')).filter(el => {
                const cs = getComputedStyle(el);
                const r = el.getBoundingClientRect();
                return cs.display !== 'none' && r.width > 0 && r.height > 0 && !el.classList.contains('is-disabled');
            });
            const found = items.find(el => {
                const t = (el.textContent || '').trim();
                return exact ? t === target : t.includes(target);
            });
            if (found) {
                found.scrollIntoView({block: 'center'});
                found.click();
                return true;
            }
            return false;
        }""",
        {"target": target, "exact": exact},
    )
    if not clicked:
        raise DomTimeoutError(f"在顶层下拉框中未找到选项: {option_text!r}")


def cleanup_all_overlays(page: Page, max_rounds: int = OVERLAY_CLOSE_MAX_ROUNDS) -> None:
    """按 z-index 从高到低无损关闭所有残留弹窗/抽屉/气泡（严禁点击确定，严禁刷新页面）。"""
    for _ in range(max_rounds):
        action = page.evaluate(
            """() => {
                const pops = Array.from(document.querySelectorAll('.el-popover.el-popper, .el-select-dropdown.el-popper')).filter(el => {
                    const cs = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 10 && r.height > 10;
                });
                if (pops.length > 0) document.body.click();

                const sels = '.el-message-box__wrapper, .el-dialog__wrapper, .el-drawer__wrapper, .cldrawer-dialog';
                const vis = [];
                for (const el of document.querySelectorAll(sels)) {
                    const cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') continue;
                    const r = el.getBoundingClientRect();
                    let ok = r.width > 80 && r.height > 80;
                    let z = parseInt(cs.zIndex, 10) || 0;
                    if (el.classList.contains('cldrawer-dialog')) {
                        if (!Array.from(el.querySelectorAll('button')).some(b => b.getBoundingClientRect().width > 0)) continue;
                        ok = true;
                        if (z === 0) z = 1500;
                    }
                    if (ok) vis.push({el, z});
                }

                if (!vis.length) {
                    const modal = Array.from(document.querySelectorAll('.v-modal')).some(m => getComputedStyle(m).display !== 'none');
                    return modal ? 'modal_wait' : 'clean';
                }

                vis.sort((a, b) => b.z - a.z);
                const top = vis[0].el;

                const directClose = top.querySelector(
                    ':scope > .el-dialog > .el-dialog__header > .el-dialog__headerbtn, ' +
                    ':scope > .el-drawer > .el-drawer__header > .el-drawer__close-btn, ' +
                    ':scope > .el-message-box .el-message-box__headerbtn'
                );
                if (directClose && directClose.getBoundingClientRect().width > 0) {
                    directClose.click();
                    return 'closed_headerbtn';
                }

                const fallbackClose = Array.from(
                    top.querySelectorAll('.el-dialog__headerbtn, .el-drawer__close-btn, .el-message-box__headerbtn, .cldrawer-dialog__header .el-icon-close, .close-btn')
                ).find(el => {
                    if (el.closest('.el-tag, .el-input, .el-select')) return false;
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden';
                });
                if (fallbackClose) {
                    fallbackClose.click();
                    return 'closed_fallback_icon';
                }

                const cancelBtn = Array.from(
                    top.querySelectorAll(':scope > .el-dialog > .el-dialog__footer button, :scope > .el-drawer button, :scope > .el-message-box button, button')
                ).find(b => {
                    const br = b.getBoundingClientRect();
                    const t = (b.textContent || '').replace(/\\s+/g, '');
                    return br.width > 0 && br.height > 0 && (t === '取消' || t === '关闭');
                });
                if (cancelBtn) {
                    cancelBtn.click();
                    return 'closed_cancel';
                }
                return 'unhandled';
            }"""
        )
        if action == "clean":
            return
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        time.sleep(0.3)

    ColorLogger.warn("清理残留浮层达到最大轮次，请留意页面是否存在未关闭弹窗")


# ===================== 单次主页面状态快照 & 精确列操作 =====================


def read_main_page_snapshot(page: Page) -> dict:
    """1 次 CDP evaluate 读取主页面全部核心状态，替代原来 5~6 次跨进程查询。"""
    return page.evaluate(
        """() => {
            const strategyTitle = (document.querySelector('span.strategy-title')?.textContent || '').trim();
            const acctText = (document.querySelector('.user-selector .selector-content')?.textContent || '').trim();
            const mAcct = acctText.match(/已选\\s*(\\d+)\\s*个/);
            const accountCount = mAcct ? parseInt(mAcct[1], 10) : 0;

            function getColSelected(colTitle) {
                const headers = Array.from(document.querySelectorAll('div.table-header'));
                const hit = headers.find(h => {
                    const sp = h.querySelector(':scope > span');
                    return sp && (sp.textContent || '').trim() === colTitle;
                });
                if (!hit) return '';
                const t = (hit.textContent || '').trim();
                const m = t.match(/已选[:：]\\s*\\S+/);
                return m ? m[0].trim() : t;
            }

            let cwAddDisabled = true;
            const cwTd = Array.from(document.querySelectorAll('td')).find(td => (td.textContent || '').includes('已选文案'));
            if (cwTd) {
                const btn = Array.from(cwTd.querySelectorAll('button')).find(b => (b.textContent || '').replace(/\\s+/g, '') === '添加');
                if (btn) cwAddDisabled = !!(btn.disabled || btn.classList.contains('is-disabled'));
            }

            return {
                strategyTitle,
                accountCount,
                materialStatus: getColSelected('创意素材'),
                copywritingStatus: getColSelected('文案'),
                cwAddDisabled,
            };
        }"""
    )


def get_strategy_title_text(page: Page) -> str:
    return page.evaluate("() => (document.querySelector('span.strategy-title')?.textContent || '').trim()")


def get_selected_account_count(page: Page) -> int:
    text = page.evaluate("() => (document.querySelector('.user-selector .selector-content')?.textContent || '').trim()")
    m = re.search(r"已选\s*(\d+)\s*个", text)
    return int(m.group(1)) if m else 0


def get_column_selected_text(page: Page, col_title: str) -> str:
    return page.evaluate(
        """(colTitle) => {
            const headers = Array.from(document.querySelectorAll('div.table-header'));
            const hit = headers.find(h => {
                const sp = h.querySelector(':scope > span');
                return sp && (sp.textContent || '').trim() === colTitle;
            });
            if (!hit) return '';
            const t = (hit.textContent || '').trim();
            const m = t.match(/已选[:：]\\s*\\S+/);
            return m ? m[0].trim() : t;
        }""",
        col_title,
    )


def click_column_header_button(page: Page, col_title: str, btn_text: str) -> None:
    """精确点击指定列标题栏内的按钮（`创意素材` 的 `清空`、`文案` 的 `乱序`/`清空`），原生点击优先，JS 兜底。"""
    marked = page.evaluate(
        """({colTitle, btnNorm}) => {
            document.querySelectorAll('[data-autocl-col-btn]').forEach(el => el.removeAttribute('data-autocl-col-btn'));
            const headers = Array.from(document.querySelectorAll('div.table-header'));
            const hit = headers.find(h => {
                const sp = h.querySelector(':scope > span');
                return sp && (sp.textContent || '').trim() === colTitle;
            });
            if (!hit) return false;
            const btn = Array.from(hit.querySelectorAll('button')).find(
                b => b.getBoundingClientRect().width > 0 && !b.disabled && !b.classList.contains('is-disabled')
                    && (b.textContent || '').replace(/\\s+/g, '') === btnNorm
            );
            if (!btn) return false;
            btn.scrollIntoView({block: 'center'});
            btn.setAttribute('data-autocl-col-btn', '1');
            return true;
        }""",
        {"colTitle": col_title, "btnNorm": _norm_text(btn_text)},
    )
    if not marked:
        raise DomTimeoutError(f"未在 `{col_title}` 列标题栏找到按钮: {btn_text!r}")

    try:
        page.locator('button[data-autocl-col-btn="1"]').first.click(timeout=2_500)
        return
    except Exception:
        js_ok = page.evaluate(
            """() => {
                const btn = document.querySelector('button[data-autocl-col-btn="1"]');
                if (!btn) return false;
                btn.click();
                return true;
            }"""
        )
        if not js_ok:
            raise DomTimeoutError(f"点击 `{col_title}` 列标题栏按钮失败: {btn_text!r}")


def get_copywriting_add_button(page: Page) -> Locator:
    page.evaluate(
        """() => {
            document.querySelectorAll('[data-autocl-cw-add]').forEach(el => el.removeAttribute('data-autocl-cw-add'));
            const cwTd = Array.from(document.querySelectorAll('td')).find(td => (td.textContent || '').includes('已选文案'));
            if (!cwTd) return;
            const btn = Array.from(cwTd.querySelectorAll('button')).find(b => (b.textContent || '').replace(/\\s+/g, '') === '添加');
            if (btn) btn.setAttribute('data-autocl-cw-add', '1');
        }"""
    )
    return page.locator('button[data-autocl-cw-add="1"]').first


def has_ks_series_check_icon(page: Page) -> bool:
    return bool(
        page.evaluate(
            """() => {
                const btn = Array.from(document.querySelectorAll('button')).find(b => (b.textContent || '').includes('配置快手号与剧集'));
                if (!btn) return false;
                const scope = btn.parentElement || btn;
                return Array.from(scope.querySelectorAll('i, svg, span')).some(el => {
                    const cls = typeof el.className === 'string' ? el.className : '';
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0 && (cls.includes('success') || cls.includes('check') || cls.includes('green'));
                });
            }"""
        )
    )

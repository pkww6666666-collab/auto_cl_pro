"""步骤共享异常、统计结构、文本规范化与确认弹窗处理。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from playwright.sync_api import Page

from reporters import ColorLogger


class StepBusinessFailure(Exception):
    """业务校验不通过或资源不足导致的受控单组跳过异常。"""

    def __init__(
        self,
        failed_step: str,
        reason: str,
        detail: str = "",
        reusable_override: Optional[list[str]] = None,
    ) -> None:
        super().__init__(f"[{failed_step}] {reason}: {detail}")
        self.failed_step = failed_step
        self.reason = reason
        self.detail = detail
        self.reusable_override = reusable_override


@dataclass
class BatchStats:
    total_attempted: int = 0
    success_count: int = 0
    failed_count: int = 0
    total_elapsed_sec: float = 0.0
    failure_reasons: dict[str, int] = field(default_factory=dict)

    def record_failure(self, reason: str) -> None:
        self.failed_count += 1
        self.failure_reasons[reason] = self.failure_reasons.get(reason, 0) + 1

    @property
    def avg_sec_per_group(self) -> float:
        return (self.total_elapsed_sec / self.total_attempted) if self.total_attempted > 0 else 0.0


def strip_adgroup_name_suffix(adgroup_name: str) -> str:
    s = (adgroup_name or "").strip()
    for pat in (
        r"[-_]\d{4,8}[-_]\d{4,6}[-_]\d+$",
        r"[-_]\d{8,14}[-_]\d+$",
        r"[-_]\d{4,8}[-_]\d{4,6}$",
        r"[-_]\d{8,14}$",
    ):
        ns = re.sub(pat, "", s)
        if ns != s:
            s = ns
            break
    return re.sub(r"[-_]衍生$", "", s).strip()


def strip_target_drama_suffix(target_drama_text: str) -> str:
    s = (target_drama_text or "").strip()
    return re.sub(r"[\s/|-]*(?:第?\d+-\d+集?|ID[:：]\d+|\(\d+\)|（\d+）)$", "", s, flags=re.IGNORECASE).strip()


def parse_roi_float(text: str) -> Optional[float]:
    m = re.search(r"\d+(?:\.\d+)?", (text or "").strip())
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def try_click_strategy_confirm_modal(page: Page) -> bool:
    """非阻塞检查并点击策略组 `账户状态已发生变化... 是否继续使用该策略？` 的 [确定] 按钮。"""
    clicked = bool(
        page.evaluate(
            """() => {
                const vis = Array.from(document.querySelectorAll('.el-message-box__wrapper, .el-dialog__wrapper')).filter(el => {
                    const cs = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 100 && r.height > 80;
                });
                vis.sort((a, b) => (parseInt(getComputedStyle(b).zIndex, 10) || 0) - (parseInt(getComputedStyle(a).zIndex, 10) || 0));
                for (const top of vis) {
                    const txt = top.textContent || '';
                    if (txt.includes('是否继续使用该策略') || txt.includes('策略中的账户状态已发生变化')) {
                        const btn = Array.from(top.querySelectorAll('button')).find(
                            b => b.getBoundingClientRect().width > 0 && (b.textContent || '').replace(/\\s+/g, '') === '确定'
                        );
                        if (btn) { btn.click(); return true; }
                    }
                }
                return false;
            }"""
        )
    )
    if clicked:
        ColorLogger.info("检测到策略组 `账户状态已发生变化` 确认框，已秒点 [确定]")
    return clicked


def try_click_reuse_config_modal(page: Page) -> bool:
    """非阻塞检查并点击切换媒体账户后弹出的 `复用配置` 弹窗中的 [复用] 按钮。"""
    clicked = bool(
        page.evaluate(
            """() => {
                const vis = Array.from(document.querySelectorAll('.el-message-box__wrapper, .el-dialog__wrapper')).filter(el => {
                    const cs = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 100 && r.height > 80;
                });
                vis.sort((a, b) => (parseInt(getComputedStyle(b).zIndex, 10) || 0) - (parseInt(getComputedStyle(a).zIndex, 10) || 0));
                for (const top of vis) {
                    const txt = top.textContent || '';
                    if (txt.includes('复用配置') || txt.includes('是否复用当前配置')) {
                        const btn = Array.from(top.querySelectorAll('button')).find(
                            b => b.getBoundingClientRect().width > 0 && (b.textContent || '').replace(/\\s+/g, '') === '复用'
                        );
                        if (btn) { btn.click(); return true; }
                    }
                }
                return false;
            }"""
        )
    )
    if clicked:
        ColorLogger.info("检测到 `复用配置` 弹窗，已秒点 [复用]")
    return clicked

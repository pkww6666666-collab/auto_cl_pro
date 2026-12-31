"""彩色分级中文日志、实时进度/ETA 与统一报表中心 (ReportHub：CSV + TXT + 3 份 Excel)。"""

from __future__ import annotations

import csv
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, Sequence

try:
    from colorama import Fore, Style, init as colorama_init
    colorama_init(autoreset=True)
except Exception:
    class _Dummy:
        def __getattr__(self, _name: str) -> str:
            return ""
    Fore = _Dummy()  # type: ignore
    Style = _Dummy()  # type: ignore


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ts_tag() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def resolve_unique_run_ts(logs_dir: Path, base_ts: str) -> str:
    """防止同一秒启动多个实例导致同名 Excel 互相覆盖与 CSV 混写。"""
    def _has_collision(tag: str) -> bool:
        for fname in (
            f"run_log_{tag}.csv",
            f"success_report_{tag}.xlsx",
            f"failed_report_{tag}.xlsx",
            f"paired_plan_{tag}.csv",
        ):
            if (logs_dir / fname).exists():
                return True
        return False

    if not _has_collision(base_ts):
        return base_ts

    pid_suffix = os.getpid() % 10000
    candidate = f"{base_ts}_{pid_suffix}"
    if not _has_collision(candidate):
        return candidate

    for idx in range(2, 1000):
        candidate = f"{base_ts}_{pid_suffix}_{idx}"
        if not _has_collision(candidate):
            return candidate
    return f"{base_ts}_{os.getpid()}"


def format_duration(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    m, s = divmod(secs, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}小时{m}分{s}秒"
    if m > 0:
        return f"{m}分{s}秒"
    return f"{s}秒"


def sanitize_filename(name: str, max_len: int = 50) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_.")
    return (cleaned or "unnamed")[:max_len]


class ColorLogger:
    """分级彩色中文终端日志器。"""

    @staticmethod
    def _emit(color: str, level: str, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"{Style.DIM}[{ts}]{Style.RESET_ALL} {color}[{level}]{Style.RESET_ALL} {msg}", flush=True)

    @classmethod
    def info(cls, msg: str) -> None:
        cls._emit(Fore.CYAN, "信息", msg)

    @classmethod
    def step(cls, msg: str) -> None:
        cls._emit(Fore.BLUE + Style.BRIGHT, "步骤", msg)

    @classmethod
    def success(cls, msg: str) -> None:
        cls._emit(Fore.GREEN + Style.BRIGHT, "成功", msg)

    @classmethod
    def warn(cls, msg: str) -> None:
        cls._emit(Fore.YELLOW + Style.BRIGHT, "告警", msg)

    @classmethod
    def error(cls, msg: str) -> None:
        cls._emit(Fore.RED + Style.BRIGHT, "错误", msg)

    @classmethod
    def banner(cls, title: str) -> None:
        sep = "=" * 72
        print(f"\n{Fore.MAGENTA}{Style.BRIGHT}{sep}\n  {title}\n{sep}{Style.RESET_ALL}", flush=True)


class RealtimeCsvWriter:
    """每次写入后立即 flush 的 utf-8-sig CSV 写入器。"""

    def __init__(self, path: Path, fieldnames: Sequence[str]) -> None:
        self.path = path
        self.fieldnames = list(fieldnames)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        need_header = not self.path.exists() or self.path.stat().st_size == 0
        self._fp = open(self.path, "a", encoding="utf-8-sig", newline="")
        self._writer = csv.DictWriter(self._fp, fieldnames=self.fieldnames)
        if need_header:
            self._writer.writeheader()
            self._fp.flush()

    def write_row(self, row: dict) -> None:
        self._writer.writerow({k: row.get(k, "") for k in self.fieldnames})
        self._fp.flush()

    def close(self) -> None:
        try:
            self._fp.flush()
            self._fp.close()
        except Exception:
            pass


class UniqueLineWriter:
    """保序去重并实时 flush 的逐行文本写入器。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seen: set[str] = set()
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                item = line.strip()
                if item:
                    self._seen.add(item)
        self._fp = open(self.path, "a", encoding="utf-8", newline="\n")

    @property
    def count(self) -> int:
        return len(self._seen)

    def add_items(self, items: Iterable[str]) -> list[str]:
        added: list[str] = []
        for raw in items:
            val = str(raw).strip()
            if val and val not in self._seen:
                self._seen.add(val)
                self._fp.write(f"{val}\n")
                added.append(val)
        if added:
            self._fp.flush()
        return added

    def close(self) -> None:
        try:
            self._fp.flush()
            self._fp.close()
        except Exception:
            pass


class RealtimeExcelWriter:
    """样式单例缓存 + 实时落盘的 Excel (.xlsx) 写入器（强制文本格式防长数字科学计数法）。"""

    def __init__(self, path: Path, headers: Sequence[str], sheet_title: str = "Sheet1") -> None:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill

        self.path = path
        self.headers = list(headers)
        self.path.parent.mkdir(parents=True, exist_ok=True)

        self._wb = Workbook()
        self._ws = self._wb.active
        self._ws.title = sheet_title
        self._ws.freeze_panes = "A2"

        # 缓存样式单例，避免每行重复实例化
        self._cell_align = Alignment(vertical="center", wrap_text=True)
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
        header_align = Alignment(horizontal="center", vertical="center")

        self._ws.append(self.headers)
        for col_idx, title in enumerate(self.headers, start=1):
            cell = self._ws.cell(row=1, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align
            self._ws.column_dimensions[cell.column_letter].width = max(len(str(title)) * 2 + 6, 16)

        self._dirty_unsaved: bool = False
        self._fallback_path: Optional[Path] = None
        self._try_save(context="初始化报表")

    def _try_save(self, context: str = "保存报表") -> bool:
        try:
            self._wb.save(self.path)
            self._dirty_unsaved = False
            return True
        except (PermissionError, OSError) as exc:
            self._dirty_unsaved = True
            ColorLogger.warn(
                f"Excel 落盘受阻（{context}，文件可能正被 Excel/WPS 打开占用）: {self.path.name} ({exc})；"
                "数据已暂存内存，将在后续写入或结束时自动重试/旁路另存"
            )
            return False

    def write_row(self, values: Sequence[object]) -> None:
        row_idx = self._ws.max_row + 1
        for col_idx, val in enumerate(values, start=1):
            text = "" if val is None else str(val)
            cell = self._ws.cell(row=row_idx, column=col_idx, value=text)
            cell.number_format = "@"
            cell.alignment = self._cell_align

            col_letter = cell.column_letter
            cur_w = self._ws.column_dimensions[col_letter].width or 16
            est_w = min(max(len(text) * 1.4 + 4, cur_w), 60)
            if est_w > cur_w:
                self._ws.column_dimensions[col_letter].width = est_w

        self._try_save(context="实时写入")

    def close(self) -> None:
        try:
            self._wb.save(self.path)
            self._dirty_unsaved = False
        except (PermissionError, OSError) as exc:
            alt_path = self.path.with_name(f"{self.path.stem}_unlocked_{os.getpid()}{self.path.suffix}")
            idx = 2
            while alt_path.exists():
                alt_path = self.path.with_name(f"{self.path.stem}_unlocked_{os.getpid()}_{idx}{self.path.suffix}")
                idx += 1
            try:
                self._wb.save(alt_path)
                self._fallback_path = alt_path
                self._dirty_unsaved = False
                ColorLogger.error(
                    f"原 Excel 文件仍被占用无法写入 ({self.path.name}: {exc})，"
                    f"已自动旁路另存完整数据至: {alt_path}"
                )
            except Exception as alt_exc:
                ColorLogger.error(
                    f"Excel 最终保存与旁路另存均失败 ({self.path.name}): 原错={exc}; 旁路错={alt_exc}"
                )
        except Exception as exc:
            ColorLogger.error(f"Excel 关闭保存异常 ({self.path.name}): {exc}")
        finally:
            try:
                self._wb.close()
            except Exception:
                pass


class ReportHub:
    """统一管理全部运行期输出文件（CSV 流水/失败名单 + TXT 可复用账户/多素材剧 + 3 份 Excel 报表）。"""

    def __init__(self, logs_dir: Path, screenshots_dir: Path, run_ts: str) -> None:
        self.logs_dir = logs_dir
        self.screenshots_dir = screenshots_dir
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)

        self.run_log_path = logs_dir / f"run_log_{run_ts}.csv"
        self.failed_list_path = logs_dir / f"failed_list_{run_ts}.csv"
        self.reusable_path = logs_dir / f"reusable_accounts_{run_ts}.txt"
        self.extra_dramas_path = logs_dir / f"extra_material_dramas_{run_ts}.txt"
        self.success_xlsx_path = logs_dir / f"success_report_{run_ts}.xlsx"
        self.failed_xlsx_path = logs_dir / f"failed_report_{run_ts}.xlsx"
        self.extra_material_xlsx_path = logs_dir / f"extra_material_report_{run_ts}.xlsx"

        self.run_log = RealtimeCsvWriter(
            self.run_log_path,
            fieldnames=[
                "group_index", "drama_name", "account_ids", "selected_materials",
                "matched_drama_version", "mode", "status", "elapsed_sec", "timestamp",
            ],
        )
        self.failed_log = RealtimeCsvWriter(
            self.failed_list_path,
            fieldnames=[
                "group_index", "drama_name", "account_ids", "failed_step",
                "reason", "detail", "screenshot_path", "timestamp",
            ],
        )
        self.reusable_writer = UniqueLineWriter(self.reusable_path)
        self.extra_dramas_writer = UniqueLineWriter(self.extra_dramas_path)
        self.success_xlsx = RealtimeExcelWriter(
            self.success_xlsx_path,
            headers=["任务执行时间", "使用账户", "对应剧名", "执行时长"],
            sheet_title="创建成功",
        )
        self.failed_xlsx = RealtimeExcelWriter(
            self.failed_xlsx_path,
            headers=["任务执行时间", "使用账户", "对应剧名", "失败原因"],
            sheet_title="创建失败",
        )
        self.extra_material_xlsx = RealtimeExcelWriter(
            self.extra_material_xlsx_path,
            headers=["剧名", "筛出时间"],
            sheet_title="素材大于3的剧",
        )

    def record_success(
        self,
        group_index: int,
        drama_name: str,
        account_ids_joined: str,
        selected_materials: list[str],
        matched_drama_version: str,
        mode: str,
        status: str,
        elapsed_sec: float,
        has_extra_materials: bool,
    ) -> None:
        done_ts = now_str()
        # 优先落盘追加型 CSV 事实源，再写 TXT 与 Excel；任一报表 I/O 异常绝不向外抛出
        try:
            self.run_log.write_row(
                {
                    "group_index": group_index,
                    "drama_name": drama_name,
                    "account_ids": account_ids_joined,
                    "selected_materials": "|".join(selected_materials),
                    "matched_drama_version": matched_drama_version,
                    "mode": mode,
                    "status": status,
                    "elapsed_sec": elapsed_sec,
                    "timestamp": done_ts,
                }
            )
        except Exception as exc:
            ColorLogger.error(f"写入 run_log.csv 成功记录失败（不影响组成功状态）: {exc}")

        if has_extra_materials:
            try:
                if self.extra_dramas_writer.add_items([drama_name]):
                    self.extra_material_xlsx.write_row([drama_name, done_ts])
            except Exception as exc:
                ColorLogger.error(f"写入多素材(>3)清单失败: {exc}")

        try:
            self.success_xlsx.write_row([done_ts, account_ids_joined, drama_name, f"{elapsed_sec}秒"])
        except Exception as exc:
            ColorLogger.error(f"写入成功报表 Excel 失败: {exc}")

    def record_failure(
        self,
        group_index: int,
        drama_name: str,
        account_ids_joined: str,
        selected_materials: list[str],
        matched_drama_version: str,
        mode: str,
        failed_step: str,
        reason: str,
        detail: str,
        screenshot_path: str,
        elapsed_sec: float,
        run_status: str,
    ) -> None:
        fail_ts = now_str()
        reason_full = f"[{failed_step}] {reason}" + (f"（{detail}）" if detail else "")
        try:
            self.failed_log.write_row(
                {
                    "group_index": group_index,
                    "drama_name": drama_name,
                    "account_ids": account_ids_joined,
                    "failed_step": failed_step,
                    "reason": reason,
                    "detail": detail,
                    "screenshot_path": screenshot_path,
                    "timestamp": fail_ts,
                }
            )
        except Exception as exc:
            ColorLogger.error(f"写入 failed_list.csv 失败: {exc}")

        try:
            self.run_log.write_row(
                {
                    "group_index": group_index,
                    "drama_name": drama_name,
                    "account_ids": account_ids_joined,
                    "selected_materials": "|".join(selected_materials),
                    "matched_drama_version": matched_drama_version,
                    "mode": mode,
                    "status": run_status,
                    "elapsed_sec": elapsed_sec,
                    "timestamp": fail_ts,
                }
            )
        except Exception as exc:
            ColorLogger.error(f"写入 run_log.csv 失败记录失败: {exc}")

        try:
            self.failed_xlsx.write_row([fail_ts, account_ids_joined, drama_name, reason_full])
        except Exception as exc:
            ColorLogger.error(f"写入失败报表 Excel 失败: {exc}")

    def close(self) -> None:
        for w in (
            self.run_log,
            self.failed_log,
            self.reusable_writer,
            self.extra_dramas_writer,
            self.success_xlsx,
            self.failed_xlsx,
            self.extra_material_xlsx,
        ):
            try:
                w.close()
            except Exception as exc:
                ColorLogger.error(f"关闭报表写入器异常: {exc}")

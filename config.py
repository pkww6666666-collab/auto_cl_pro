"""集中管理常量、超时阈值与 settings.ini 动态配置加载器。"""

from __future__ import annotations

import configparser
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from reporters import ColorLogger

PROJECT_ROOT = Path(__file__).resolve().parent
LOGS_DIR = PROJECT_ROOT / "logs"
SCREENSHOTS_DIR = LOGS_DIR / "screenshots"

DEFAULT_ACCOUNTS_FILE = PROJECT_ROOT / "accounts.txt"
DEFAULT_DRAMAS_FILE = PROJECT_ROOT / "dramas.txt"
DEFAULT_SETTINGS_FILE = PROJECT_ROOT / "settings.ini"

DEFAULT_CDP_URL = "http://127.0.0.1:9222"
TARGET_URL_PREFIX = "https://cl.mobgi.com/promotion/ad/kuaishou/batch/"

# 默认业务参数
STRATEGY_GROUP_NAME = "pkw-出价-0.95"
MATERIAL_DIRECTORIES = ["pkw素材", "pkw111111111"]
MATERIAL_USAGE_STATUS = "未使用"

COPYWRITING_CATEGORY = "pkw1"
COPYWRITING_SELECT_COUNT = 15
COPYWRITING_GROUP_LIMIT = 3

ACCOUNTS_PER_GROUP = 5
MAX_MATERIALS_PER_GROUP = 3
CREATIVE_GROUP_VIDEO_COUNT = 1

PAY_MODE_TARGET = "观看广告解锁"
ROI_TARGET_VALUE = 0.95
CONVERT_TARGET_KEYWORD = "首日变现ROI(短剧IAA专用)"
EXPECTED_BID_TEXT = "无"

# 剧集匹配正则：优先 1-1（防误勾 11-1、21-1），无 1-1 时兜底 -1（防误勾 -11、-21）
EPISODE_1_1_PATTERN = r"(?<!\d)1-1(?:\s*|集)?$"
EPISODE_FALLBACK_1_PATTERN = r"(?<![\d-])-\s*1(?:\s*|集)?$"

# 超时与自适应轮询参数
TIMEOUT_SHORT_MS = 5_000
TIMEOUT_NORMAL_MS = 15_000
TIMEOUT_LONG_MS = 30_000
TIMEOUT_PREVIEW_MS = 90_000
TIMEOUT_UPLOAD_MODAL_MS = 60_000

POLL_FAST_SEC = 0.12
POLL_NORMAL_SEC = 0.22
LIST_STABLE_WAIT_SEC = 0.45
SYNC_POLL_RETRY_MAX = 3
SYNC_POLL_WAIT_SEC = 2.5
OVERLAY_CLOSE_MAX_ROUNDS = 10

_DIR_SPLIT_RE = re.compile(r"[,，|;；]+")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}$")
_REL_DAYS_RE = re.compile(r"^-(\d+)\s*d$", re.IGNORECASE)


class SettingsValidationError(ValueError):
    """settings.ini 配置项格式校验错误。"""


def _read_ini_auto_encoding(path: Path) -> str:
    if not path.exists():
        raise FileNotFoundError(f"配置文件不存在: {path}")
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError("auto", b"", 0, 1, f"无法识别配置文件编码: {path}")


def _resolve_datetime_expr(expr: str, is_end: bool) -> str:
    raw = (expr or "").strip()
    if not raw:
        return ""
    if raw.lower() == "today":
        return datetime.now().strftime("%Y-%m-%d 23:59:59" if is_end else "%Y-%m-%d 00:00:00")
    m_rel = _REL_DAYS_RE.fullmatch(raw)
    if m_rel:
        dt = datetime.now() - timedelta(days=int(m_rel.group(1)))
        return dt.strftime("%Y-%m-%d 23:59:59" if is_end else "%Y-%m-%d 00:00:00")
    if _DATE_ONLY_RE.fullmatch(raw):
        try:
            datetime.strptime(raw, "%Y-%m-%d")
        except ValueError as exc:
            raise SettingsValidationError(f"上传时间日期非法（不存在的日历日期）: {raw!r}") from exc
        return f"{raw} {'23:59:59' if is_end else '00:00:00'}"
    if _DATETIME_RE.fullmatch(raw):
        norm = re.sub(r"\s+", " ", raw)
        try:
            datetime.strptime(norm, "%Y-%m-%d %H:%M:%S")
        except ValueError as exc:
            raise SettingsValidationError(f"上传时间非法（不存在的日期或时刻）: {raw!r}") from exc
        return norm
    raise SettingsValidationError(
        f"上传时间格式非法: {raw!r}（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM:SS、today、-30d 或留空）"
    )


def _extract_roi_from_strategy(strategy_name: str) -> Optional[float]:
    m = re.search(r"(\d+\.\d+)\s*$", (strategy_name or "").strip())
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


@dataclass
class AppSettings:
    """从 settings.ini 加载的动态业务配置。"""

    source_path: Optional[Path] = None
    strategy_group: str = STRATEGY_GROUP_NAME
    roi_target: Optional[float] = ROI_TARGET_VALUE
    pay_mode: str = PAY_MODE_TARGET

    material_dirs: list[str] = field(default_factory=lambda: list(MATERIAL_DIRECTORIES))
    upload_start_expr: str = ""
    upload_end_expr: str = "today"
    usage_status: str = MATERIAL_USAGE_STATUS

    copywriting_category: str = COPYWRITING_CATEGORY
    copywriting_reset_on_batch_start: bool = True
    copywriting_select_count: int = COPYWRITING_SELECT_COUNT
    copywriting_group_limit: int = COPYWRITING_GROUP_LIMIT

    drama_search_type: str = "短剧版本名称"
    drama_sync_mode: str = "按短剧版本名称同步"
    drama_sync_count: int = 200
    drama_version_keyword: str = "pkw"

    accounts_per_group: int = ACCOUNTS_PER_GROUP
    max_materials_per_group: int = MAX_MATERIALS_PER_GROUP

    def resolve_upload_start(self) -> str:
        return _resolve_datetime_expr(self.upload_start_expr, is_end=False)

    def resolve_upload_end(self) -> str:
        return _resolve_datetime_expr(self.upload_end_expr, is_end=True)


_KNOWN_SETTINGS_SCHEMA: dict[str, set[str]] = {
    "strategy": {"strategy_group", "roi_target", "pay_mode"},
    "material": {"material_dirs", "upload_start_time", "upload_end_time", "usage_status"},
    "copywriting": {"category", "reset_on_batch_start", "select_count", "group_limit"},
    "drama": {"search_type", "sync_mode", "sync_count", "version_keyword"},
    "batch": {"accounts_per_group", "max_materials_per_group"},
}


def load_settings(path: Path = DEFAULT_SETTINGS_FILE) -> AppSettings:
    """读取并严格校验 settings.ini。"""
    text = _read_ini_auto_encoding(path)
    # 仅允许行首注释（默认 comment_prefixes=('#', ';')），禁用行内注释防止 material_dirs 中的 ';' 被静默截断
    parser = configparser.ConfigParser(inline_comment_prefixes=())
    parser.read_string(text)

    for sec in parser.sections():
        if sec not in _KNOWN_SETTINGS_SCHEMA:
            ColorLogger.warn(f"配置文件包含未知配置段 [{sec}]，已忽略（请确认是否拼写错误）")
            continue
        unknown_keys = sorted(set(parser.options(sec)) - _KNOWN_SETTINGS_SCHEMA[sec])
        if unknown_keys:
            ColorLogger.warn(
                f"配置文件 [{sec}] 包含未知配置项: {', '.join(unknown_keys)}（将忽略，请确认是否拼写错误）"
            )

    def _get(section: str, key: str, default: str = "") -> str:
        return parser.get(section, key).strip() if parser.has_option(section, key) else default

    def _get_int(section: str, key: str, default: int, min_val: int = 1) -> int:
        raw = _get(section, key, str(default))
        try:
            val = int(raw)
        except ValueError as exc:
            raise SettingsValidationError(f"[{section}] {key} 必须为整数，当前: {raw!r}") from exc
        if val < min_val:
            raise SettingsValidationError(f"[{section}] {key} 必须 >= {min_val}，当前: {val}")
        return val

    def _get_bool(section: str, key: str, default: bool) -> bool:
        raw = _get(section, key, "true" if default else "false").lower()
        if raw in ("true", "1", "yes", "on", "是"):
            return True
        if raw in ("false", "0", "no", "off", "否"):
            return False
        raise SettingsValidationError(f"[{section}] {key} 必须为 true/false，当前: {raw!r}")

    strategy_group = _get("strategy", "strategy_group", STRATEGY_GROUP_NAME)
    roi_raw = _get("strategy", "roi_target", "auto")
    if not roi_raw:
        roi_target: Optional[float] = None
    elif roi_raw.lower() == "auto":
        roi_target = _extract_roi_from_strategy(strategy_group)
        if roi_target is None or not math.isfinite(roi_target) or roi_target <= 0:
            raise SettingsValidationError(
                f"[strategy] roi_target=auto 无法从策略组 {strategy_group!r} 末尾提取有效正数 ROI；"
                "请直接填写具体数字（如 0.95）或留空以显式关闭 ROI 校验"
            )
    else:
        try:
            roi_target = float(roi_raw)
        except ValueError as exc:
            raise SettingsValidationError(
                f"[strategy] roi_target 必须为数字、auto 或留空，当前: {roi_raw!r}"
            ) from exc
        if not math.isfinite(roi_target) or roi_target <= 0:
            raise SettingsValidationError(
                f"[strategy] roi_target 必须为大于 0 的有限数字，当前: {roi_raw!r}"
            )

    pay_mode = _get("strategy", "pay_mode", PAY_MODE_TARGET)

    dirs_raw = _get("material", "material_dirs", "")
    if not dirs_raw or dirs_raw == "全部":
        material_dirs: list[str] = []
    else:
        material_dirs = [d.strip() for d in _DIR_SPLIT_RE.split(dirs_raw) if d.strip() and d.strip() != "全部"]

    upload_start_expr = _get("material", "upload_start_time", "")
    upload_end_expr = _get("material", "upload_end_time", "today")
    resolved_start = _resolve_datetime_expr(upload_start_expr, is_end=False)
    resolved_end = _resolve_datetime_expr(upload_end_expr, is_end=True)
    if resolved_start and resolved_end and resolved_start > resolved_end:
        raise SettingsValidationError(
            f"[material] 上传开始时间 ({resolved_start}) 晚于结束时间 ({resolved_end})"
        )

    usage_status = _get("material", "usage_status", MATERIAL_USAGE_STATUS) or MATERIAL_USAGE_STATUS

    cw_cat = _get("copywriting", "category", COPYWRITING_CATEGORY)
    if cw_cat == "所有分类":
        cw_cat = ""
    cw_reset = _get_bool("copywriting", "reset_on_batch_start", True)
    cw_select_cnt = _get_int("copywriting", "select_count", COPYWRITING_SELECT_COUNT, min_val=1)
    cw_group_limit = _get_int("copywriting", "group_limit", COPYWRITING_GROUP_LIMIT, min_val=1)

    drama_search_type = _get("drama", "search_type", "短剧版本名称") or "短剧版本名称"
    if drama_search_type in ("短剧ID", "短剧版本ID"):
        raise SettingsValidationError(
            f"[drama] search_type={drama_search_type!r} 与当前按剧名配对模式不兼容，仅支持 '短剧版本名称' 或 '短剧名称'"
        )
    if drama_search_type not in ("短剧版本名称", "短剧名称"):
        raise SettingsValidationError(f"[drama] search_type 非法: {drama_search_type!r}")
    drama_sync_mode = _get("drama", "sync_mode", "按短剧版本名称同步") or "按短剧版本名称同步"
    if drama_sync_mode not in ("按短剧版本名称同步", "按短剧数量同步", "全量同步"):
        raise SettingsValidationError(f"[drama] sync_mode 非法: {drama_sync_mode!r}")
    drama_sync_count = _get_int("drama", "sync_count", 200, min_val=1)
    drama_version_keyword = _get("drama", "version_keyword", "pkw")

    acc_per_group = _get_int("batch", "accounts_per_group", ACCOUNTS_PER_GROUP, min_val=1)
    max_mat_per_group = _get_int("batch", "max_materials_per_group", MAX_MATERIALS_PER_GROUP, min_val=1)

    return AppSettings(
        source_path=path,
        strategy_group=strategy_group,
        roi_target=roi_target,
        pay_mode=pay_mode,
        material_dirs=material_dirs,
        upload_start_expr=upload_start_expr,
        upload_end_expr=upload_end_expr,
        usage_status=usage_status,
        copywriting_category=cw_cat,
        copywriting_reset_on_batch_start=cw_reset,
        copywriting_select_count=cw_select_cnt,
        copywriting_group_limit=cw_group_limit,
        drama_search_type=drama_search_type,
        drama_sync_mode=drama_sync_mode,
        drama_sync_count=drama_sync_count,
        drama_version_keyword=drama_version_keyword,
        accounts_per_group=acc_per_group,
        max_materials_per_group=max_mat_per_group,
    )

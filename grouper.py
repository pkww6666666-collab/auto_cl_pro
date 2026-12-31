"""账户与剧名清洗、严格 5 户切片配对、已配对表加载与高速缓存版同源防串剧校验。"""

from __future__ import annotations

import csv
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Sequence

from config import ACCOUNTS_PER_GROUP, LOGS_DIR
from reporters import ColorLogger

_ACCOUNT_SPLIT_RE = re.compile(r"[\s,，;；|｜、]+")
_PURE_DIGITS_RE = re.compile(r"^[0-9]+$")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff]+")
_PUNCT_STRIP_RE = re.compile(r"[\s:：,，.。!！?？;；、~～·•\-—_《》〈〉「」『』【】()（）\[\]\"'“”‘’]+")
_VIDEO_EXT_RE = re.compile(r"\.(mp4|mov|mkv|avi|flv|wmv|webm)$", re.IGNORECASE)
_MATERIAL_SUFFIX_RE = re.compile(
    r"(?:[-_\s]+(?:衍生[a-z0-9]*|衍生版|版本[a-z0-9]*|混剪[a-z0-9]*|二创[a-z0-9]*|\d{1,3})|[（(](?:衍生|版本)[a-z0-9]*[）)])$",
    re.IGNORECASE,
)


@lru_cache(maxsize=64)
def _get_same_drama_tail_re(version_keyword: str = "pkw") -> re.Pattern[str]:
    """预编译并缓存动态版本关键词白名单正则，避免高频调用重复编译。"""
    kw = (version_keyword or "").strip()
    kw_pat = f"(?:{re.escape(kw)})?" if kw else ""
    return re.compile(
        rf"^[-_\s()（）【】]*{kw_pat}[-_\s()（）【】]*(?:\d+|第[一二三四五六七八九十\d]+[季部])?[-_\s()（）【】]*{kw_pat}$",
        re.IGNORECASE,
    )


@dataclass
class PairedGroup:
    group_index: int
    drama_name: str
    account_ids: list[str]

    @property
    def account_ids_joined(self) -> str:
        return "|".join(self.account_ids)


@dataclass
class PairingResult:
    groups: list[PairedGroup]
    raw_account_count: int
    unique_account_count: int
    duplicate_accounts: list[str]
    raw_drama_count: int
    unique_drama_count: int
    duplicate_dramas: list[str]
    unassigned_full_group_accounts: list[str]
    unassigned_remainder_accounts: list[str]
    unassigned_dramas: list[str]
    paired_csv_path: Path | None = None
    unassigned_txt_path: Path | None = None

    @property
    def total_unassigned_accounts(self) -> int:
        return len(self.unassigned_full_group_accounts) + len(self.unassigned_remainder_accounts)


class InputValidationError(ValueError):
    """输入文件格式校验错误。"""


def _read_text_auto_encoding(path: Path) -> str:
    if not path.exists():
        raise FileNotFoundError(f"输入文件不存在: {path}")
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError("auto", b"", 0, 1, f"无法识别文件编码: {path}")


def normalize_drama_text(text: str) -> str:
    if not text:
        return ""
    return unicodedata.normalize("NFC", text.replace("\u3000", " ").replace("\u00a0", " ")).strip()


def _strip_punct(text: str) -> str:
    return _PUNCT_STRIP_RE.sub("", text or "")


def is_same_drama(name_a: str, name_b: str, version_keyword: str = "pkw") -> bool:
    """剧名同源匹配函数：强制前缀锚定 + 尾部白名单正则（兼容中英文标点差异），严防串剧。"""
    a = normalize_drama_text(name_a)
    b = normalize_drama_text(name_b)
    if not a or not b:
        return False

    tail_re = _get_same_drama_tail_re(version_keyword.strip().lower())

    def _check_pair(s1: str, s2: str) -> bool:
        if not s1 or not s2:
            return False
        shorter, longer = (s1, s2) if len(s1) <= len(s2) else (s2, s1)
        if not longer.startswith(shorter):
            return False
        return bool(tail_re.fullmatch(longer[len(shorter):]))

    return _check_pair(a, b) or _check_pair(_strip_punct(a), _strip_punct(b))


def extract_material_stem(material_name: str) -> str:
    """从素材文件名提取主干：去扩展名、截取 `_` 前主干并剥离 `-版本1`/`-衍生`/`-1` 等素材后缀。"""
    name = _VIDEO_EXT_RE.sub("", normalize_drama_text(material_name))
    if "_" in name:
        name = name.split("_", 1)[0]
    for _ in range(3):
        cleaned = _MATERIAL_SUFFIX_RE.sub("", name).strip()
        if cleaned and cleaned != name:
            name = cleaned
        else:
            break
    return name.strip()


def parse_accounts_file(path: Path) -> tuple[list[str], int, list[str]]:
    content = _read_text_auto_encoding(path)
    unique_accounts: list[str] = []
    seen: set[str] = set()
    duplicates: list[str] = []
    raw_count = 0

    for line_no, raw_line in enumerate(content.splitlines(), start=1):
        stripped = _ZERO_WIDTH_RE.sub("", raw_line).strip()
        if not stripped or stripped.startswith("#"):
            continue
        for raw_token in (t.strip() for t in _ACCOUNT_SPLIT_RE.split(stripped) if t.strip()):
            token = unicodedata.normalize("NFKC", _ZERO_WIDTH_RE.sub("", raw_token)).strip()
            if not _PURE_DIGITS_RE.fullmatch(token):
                raise InputValidationError(
                    f"账户文件校验失败！文件: {path}，第 {line_no} 行存在非纯数字内容: {raw_token!r}（原行: {raw_line.strip()!r}）"
                )
            raw_count += 1
            if token in seen:
                duplicates.append(token)
            else:
                seen.add(token)
                unique_accounts.append(token)

    return unique_accounts, raw_count, duplicates


def parse_dramas_file(path: Path) -> tuple[list[str], int, list[str]]:
    content = _read_text_auto_encoding(path)
    unique_dramas: list[str] = []
    seen: set[str] = set()
    duplicates: list[str] = []
    raw_count = 0

    for raw_line in content.splitlines():
        name = normalize_drama_text(_ZERO_WIDTH_RE.sub("", raw_line))
        if not name or name.startswith("#"):
            continue
        raw_count += 1
        if name in seen:
            duplicates.append(name)
        else:
            seen.add(name)
            unique_dramas.append(name)

    return unique_dramas, raw_count, duplicates


def pair_accounts_and_dramas(
    accounts_path: Path,
    dramas_path: Path,
    timestamp: str,
    logs_dir: Path = LOGS_DIR,
    accounts_per_group: int = ACCOUNTS_PER_GROUP,
) -> PairingResult:
    unique_accounts, raw_acc_cnt, dup_accounts = parse_accounts_file(accounts_path)
    unique_dramas, raw_drama_cnt, dup_dramas = parse_dramas_file(dramas_path)

    if dup_accounts:
        ColorLogger.warn(f"账户列表检测到 {len(dup_accounts)} 个重复项，已保序去重（示例: {', '.join(dup_accounts[:5])}）")
    if dup_dramas:
        ColorLogger.warn(f"剧名列表检测到 {len(dup_dramas)} 个重复项，已保序去重（示例: {', '.join(dup_dramas[:5])}）")

    full_group_count = len(unique_accounts) // accounts_per_group
    full_chunks = [
        unique_accounts[i * accounts_per_group : (i + 1) * accounts_per_group]
        for i in range(full_group_count)
    ]
    remainder_accounts = unique_accounts[full_group_count * accounts_per_group :]

    k = min(full_group_count, len(unique_dramas))
    groups = [PairedGroup(i + 1, unique_dramas[i], full_chunks[i]) for i in range(k)]

    unassigned_full: list[str] = [acc for chunk in full_chunks[k:] for acc in chunk]
    unassigned_dramas = unique_dramas[k:]

    logs_dir.mkdir(parents=True, exist_ok=True)
    paired_csv_path = logs_dir / f"paired_plan_{timestamp}.csv"
    unassigned_txt_path = logs_dir / f"unassigned_{timestamp}.txt"

    with open(paired_csv_path, "w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=["group_index", "drama_name", "account_ids"])
        writer.writeheader()
        for g in groups:
            writer.writerow(
                {"group_index": g.group_index, "drama_name": g.drama_name, "account_ids": g.account_ids_joined}
            )
        fp.flush()

    lines = [
        f"# 未分配清单（生成时间: {timestamp}）",
        "",
        f"## 1. 超出剧名数量的整组未分配账户（{len(unassigned_full)} 个）",
        *(unassigned_full or ["（无）"]),
        "",
        f"## 2. 末尾不足 {accounts_per_group} 个的余数账户（{len(remainder_accounts)} 个，严禁强行成组）",
        *(remainder_accounts or ["（无）"]),
        "",
        f"## 3. 未分配多余剧名（{len(unassigned_dramas)} 部）",
        *(unassigned_dramas or ["（无）"]),
    ]
    unassigned_txt_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return PairingResult(
        groups=groups,
        raw_account_count=raw_acc_cnt,
        unique_account_count=len(unique_accounts),
        duplicate_accounts=dup_accounts,
        raw_drama_count=raw_drama_cnt,
        unique_drama_count=len(unique_dramas),
        duplicate_dramas=dup_dramas,
        unassigned_full_group_accounts=unassigned_full,
        unassigned_remainder_accounts=remainder_accounts,
        unassigned_dramas=unassigned_dramas,
        paired_csv_path=paired_csv_path,
        unassigned_txt_path=unassigned_txt_path,
    )


def load_paired_csv(path: Path, accounts_per_group: int = ACCOUNTS_PER_GROUP) -> list[PairedGroup]:
    content = _read_text_auto_encoding(path)
    reader = csv.DictReader(content.splitlines())
    if not reader.fieldnames or not {"group_index", "drama_name", "account_ids"}.issubset(set(reader.fieldnames)):
        raise InputValidationError(f"配对表缺少必需列 group_index/drama_name/account_ids: {path}")

    groups: list[PairedGroup] = []
    seen_group_indices: set[int] = set()
    seen_accounts: dict[str, int] = {}

    for row_no, row in enumerate(reader, start=2):
        idx_str = unicodedata.normalize("NFKC", _ZERO_WIDTH_RE.sub("", row.get("group_index") or "")).strip()
        drama = normalize_drama_text(_ZERO_WIDTH_RE.sub("", row.get("drama_name") or ""))
        acc_str = (row.get("account_ids") or "").strip()
        if not idx_str and not drama and not acc_str:
            continue
        if not _PURE_DIGITS_RE.fullmatch(idx_str):
            raise InputValidationError(f"配对表 {path} 第 {row_no} 行 group_index 非法: {idx_str!r}")
        grp_idx = int(idx_str)
        if grp_idx < 1:
            raise InputValidationError(f"配对表 {path} 第 {row_no} 行 group_index 必须 >= 1: {grp_idx}")
        if grp_idx in seen_group_indices:
            raise InputValidationError(f"配对表 {path} 第 {row_no} 行存在重复 group_index: {grp_idx}")
        seen_group_indices.add(grp_idx)

        if not drama:
            raise InputValidationError(f"配对表 {path} 第 {row_no} 行 drama_name 为空")
        accs = [
            unicodedata.normalize("NFKC", _ZERO_WIDTH_RE.sub("", a)).strip()
            for a in acc_str.split("|")
            if a.strip()
        ]
        if len(accs) != accounts_per_group:
            raise InputValidationError(
                f"配对表 {path} 第 {row_no} 行每组为 {len(accs)} 户，"
                f"与当前 settings.ini 的 accounts_per_group={accounts_per_group} 不一致（实际: {acc_str!r}）"
            )
        if any(not _PURE_DIGITS_RE.fullmatch(a) for a in accs):
            raise InputValidationError(
                f"配对表 {path} 第 {row_no} 行 account_ids 存在非纯数字 ID（用 | 分隔），实际: {acc_str!r}"
            )
        if len(set(accs)) != len(accs):
            raise InputValidationError(f"配对表 {path} 第 {row_no} 行组内存在重复账户 ID: {acc_str!r}")
        for a in accs:
            if a in seen_accounts:
                raise InputValidationError(
                    f"配对表 {path} 第 {row_no} 行账户 {a} 与第 {seen_accounts[a]} 组重复（严禁跨组重复分配同一账户）"
                )
            seen_accounts[a] = grp_idx

        groups.append(PairedGroup(grp_idx, drama, accs))
    return groups


def print_pairing_summary(result: PairingResult, accounts_per_group: int = ACCOUNTS_PER_GROUP) -> None:
    ColorLogger.banner("自动配对摘要")
    ColorLogger.info(
        f"账户输入: 原始 {result.raw_account_count} 个 → 去重后 {result.unique_account_count} 个"
        f"（重复 {len(result.duplicate_accounts)} 个）"
    )
    ColorLogger.info(
        f"剧名输入: 原始 {result.raw_drama_count} 部 → 去重后 {result.unique_drama_count} 部"
        f"（重复 {len(result.duplicate_dramas)} 部）"
    )
    ColorLogger.success(f"配对成功总组数 K = {len(result.groups)} 组（每组严格 {accounts_per_group} 户）")
    ColorLogger.info(
        f"未分配账户: 共 {result.total_unassigned_accounts} 个"
        f"（整组多余 {len(result.unassigned_full_group_accounts)} 个 + 末尾余数 {len(result.unassigned_remainder_accounts)} 个）"
    )
    ColorLogger.info(f"未分配剧名: 共 {len(result.unassigned_dramas)} 部")
    if result.paired_csv_path:
        ColorLogger.info(f"配对清单已落盘: {result.paired_csv_path}")
    if result.unassigned_txt_path:
        ColorLogger.info(f"未分配清单已落盘: {result.unassigned_txt_path}")


def _run_unit_tests() -> None:
    import tempfile

    positive: Sequence[tuple[str, str, str]] = [
        ("雪地里的肉包子", "雪地里的肉包子2", "pkw"),
        ("雪地里的肉包子", "雪地里的肉包子-2pkw", "pkw"),
        ("岁月终相逢", "岁月终相逢zwx", "zwx"),
        ("玫瑰梦:厂长的掌上宝珠", "玫瑰梦：厂长的掌上宝珠", "pkw"),
        ("非遗游神：我扮神明斩妖魔", "非遗游神 我扮神明斩妖魔", "pkw"),
        ("修仙从执掌机缘开始第一季", "修仙从执掌机缘开始", "pkw"),
    ]
    for a, b, kw in positive:
        assert is_same_drama(a, b, version_keyword=kw), f"期望 True: ({a}, {b}, {kw})"
        assert is_same_drama(b, a, version_keyword=kw), f"期望对称 True: ({b}, {a}, {kw})"

    negative: Sequence[tuple[str, str]] = [
        ("包子", "雪地里的肉包子"),
        ("桃花", "桃花劫"),
        ("桃花", "桃花源记_pkw"),
    ]
    for a, b in negative:
        assert not is_same_drama(a, b), f"期望 False: ({a}, {b})"

    assert extract_material_stem("帅府福星小卯卯-衍生") == "帅府福星小卯卯"
    assert extract_material_stem("非遗游神：我扮神明斩妖魔-版本1.mp4") == "非遗游神：我扮神明斩妖魔"
    assert extract_material_stem("七零好姻缘_4-衍生") == "七零好姻缘"

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        af = tp / "a.txt"
        df = tp / "d.txt"
        af.write_text("1001,1002 1003|1004;1005\n1006 1007\n", encoding="utf-8")
        df.write_text("剧A\n剧B\n", encoding="utf-8")
        r = pair_accounts_and_dramas(af, df, "t", logs_dir=tp / "logs")
        assert len(r.groups) == 1 and r.unassigned_remainder_accounts == ["1006", "1007"]
        loaded = load_paired_csv(r.paired_csv_path)  # type: ignore[arg-type]
        assert len(loaded) == 1 and loaded[0].drama_name == "剧A"

    ColorLogger.success("grouper.py 全部单元测试通过！")


if __name__ == "__main__":
    _run_unit_tests()

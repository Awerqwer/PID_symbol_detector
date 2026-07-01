#!/usr/bin/env python3
"""
Count F&G devices and AI/AO/DI/DO I/O points from P&ID / process drawings.

DWG is a proprietary binary format, so this tool converts DWG to DXF first when
an external converter is available. It can parse ASCII DXF directly with only
the Python standard library, and optionally uses ezdxf/openpyxl when installed.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


IO_TYPES = ("AI", "AO", "DI", "DO")


DEFAULT_CONFIG = {
    "fire_gas_keywords": [
        "F&G",
        "FIRE",
        "GAS",
        "FLAME",
        "SMOKE",
        "HEAT",
        "H2S",
        "LEL",
        "UV",
        "IR",
        "MCP",
        "HORN",
        "BEACON",
        "SOUNDER",
        "FGS",
        "火",
        "气",
        "可燃",
        "有毒",
        "硫化氢",
        "烟",
        "温",
        "手报",
        "声光",
        "火焰",
        "探测",
        "报警",
        "按钮",
    ],
    "fire_gas_tag_regex": [
        r"\b(?:GD|GT|FD|FDT|SD|HD|MCP|PB|HS|BE|HN|F&G)[-_ ]?\d+[A-Z0-9-]*\b",
        r"(?:可燃|有毒|火焰|烟|感温|手报|声光|报警|探测器)[A-Z0-9\u4e00-\u9fff-]*",
    ],
    "io_row_regex": [
        r"\b(?P<io_type>AI|AO|DI|DO)\b[^\n\r]{0,120}?(?P<tag>[A-Z]{1,5}[-_ ]?\d{2,}[A-Z0-9-]*)",
        r"(?P<tag>[A-Z]{1,5}[-_ ]?\d{2,}[A-Z0-9-]*)[^\n\r]{0,120}?\b(?P<io_type>AI|AO|DI|DO)\b",
    ],
    "instrument_tag_regex": [
        r"\b(?P<tag>[A-Z]{1,5}[-_ ]?\d{2,}[A-Z0-9-]*)\b",
    ],
    "io_signal_keywords": {
        "AI": ["AI", "ANALOG INPUT", "模拟量输入", "模拟输入", "4-20MA", "4~20MA", "4－20MA"],
        "AO": ["AO", "ANALOG OUTPUT", "模拟量输出", "模拟输出"],
        "DI": ["DI", "DIGITAL INPUT", "开关量输入", "数字量输入", "干接点输入", "状态", "报警输入"],
        "DO": ["DO", "DIGITAL OUTPUT", "开关量输出", "数字量输出", "继电器输出", "控制输出"],
    },
    # ISA-5.1 位号首字母(被测变量)+功能字母 兜底推断表：当图纸上完全没有出现
    # "AI/AO/DI/DO" 这类信号类型文字时（P&ID 上大多数情况就是如此，信号类型
    # 通常只在 I/O 清单/接线图里才会写明），用位号本身的功能代号做兜底判断。
    # 键为大写、已去除数字和分隔符后的位号字母部分；按最长前缀优先匹配。
    "isa_tag_io_fallback": {
        "XV": "DO", "SOV": "DO", "ESDV": "DO", "UV": "DO", "XY": "DO", "HS": "DO",
        "MOV": "DO",
        "PSH": "DI", "PSL": "DI", "PSHH": "DI", "PSLL": "DI",
        "LSH": "DI", "LSL": "DI", "LSHH": "DI", "LSLL": "DI",
        "TSH": "DI", "TSL": "DI", "FSH": "DI", "FSL": "DI",
        "ZSH": "DI", "ZSL": "DI", "ZS": "DI", "GS": "DI",
        "PT": "AI", "PDT": "AI", "TT": "AI", "LT": "AI", "FT": "AI",
        "AT": "AI", "PIT": "AI", "TIT": "AI", "LIT": "AI", "FIT": "AI",
        "PC": "AO", "TC": "AO", "LC": "AO", "FC": "AO",
    },
    "summary_only_unique_tags": True,
    "enable_isa_fallback": True,
}


@dataclass
class TextItem:
    source: str
    entity_type: str
    layer: str
    text: str
    x: Optional[float] = None
    y: Optional[float] = None
    block: str = ""
    attrib_tag: str = ""


@dataclass
class BlockInsert:
    source: str
    block: str
    layer: str
    x: Optional[float]
    y: Optional[float]
    attributes: Dict[str, str] = field(default_factory=dict)


@dataclass
class Finding:
    source: str
    category: str
    tag: str
    io_type: str = ""
    description: str = ""
    layer: str = ""
    block: str = ""
    x: Optional[float] = None
    y: Optional[float] = None
    evidence: str = ""


def load_config(path: Optional[Path]) -> dict:
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    if not path:
        return config
    with path.open("r", encoding="utf-8") as f:
        user_config = json.load(f)
    deep_update(config, user_config)
    return config


def deep_update(base: dict, patch: dict) -> None:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            deep_update(base[key], value)
        else:
            base[key] = value


_UNICODE_ESCAPE_RE = re.compile(r"\\[UuMm]\+([0-9A-Fa-f]{4})")


def normalize_text(text: str) -> str:
    # 旧版/部分中文 DXF 会把非 ASCII 字符（比如中文）编码成 AutoCAD 的
    # \U+XXXX（Unicode）转义序列，必须先还原，否则中文位号/说明会丢失。
    text = _UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    replacements = {
        "\\P": "\n",
        "\\~": " ",
        "%%C": "Ø",
        "%%D": "°",
        "%%P": "±",
        "\u3000": " ",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    text = re.sub(r"\\[A-Za-z][^;]*;", "", text)
    text = re.sub(r"[{}]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def as_float(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def first_code(entity: Sequence[Tuple[str, str]], code: str) -> str:
    for c, value in entity:
        if c == code:
            return value
    return ""


def all_codes(entity: Sequence[Tuple[str, str]], code: str) -> List[str]:
    return [value for c, value in entity if c == code]


def read_dxf_lines(path: Path, encoding: Optional[str] = None) -> List[str]:
    with path.open("rb") as f:
        head = f.read(24)
    if head.startswith(b"AutoCAD Binary DXF"):
        raise ValueError(
            f"{path} 是二进制 DXF，本工具只能解析 ASCII DXF。"
            "请在转换/另存为 DXF 时选择 ASCII 格式，或安装 ezdxf（能直接读二进制/DWG 之外的 DXF）。"
        )
    candidates = [encoding] if encoding else ["utf-8", "gb18030", "gbk", "big5"]
    last_err: Optional[Exception] = None
    for enc in candidates:
        if not enc:
            continue
        try:
            with path.open("r", encoding=enc, errors="strict") as f:
                return [line.rstrip("\r\n") for line in f]
        except (UnicodeDecodeError, LookupError) as exc:
            last_err = exc
            continue
    # 都失败则退回宽松模式，保证流程不中断，但可能出现乱码。
    with path.open("r", encoding="utf-8", errors="replace") as f:
        return [line.rstrip("\r\n") for line in f]


def parse_ascii_dxf(path: Path, encoding: Optional[str] = None) -> Tuple[List[TextItem], List[BlockInsert]]:
    pairs: List[Tuple[str, str]] = []
    lines = read_dxf_lines(path, encoding)
    if len(lines) < 2 or lines[0].strip() != "0":
        raise ValueError(f"{path} does not look like an ASCII DXF file")
    for i in range(0, len(lines) - 1, 2):
        pairs.append((lines[i].strip(), lines[i + 1]))

    entities: List[Tuple[str, List[Tuple[str, str]]]] = []
    in_entities = False
    current_type = ""
    current_data: List[Tuple[str, str]] = []

    i = 0
    while i < len(pairs):
        code, value = pairs[i]
        if code == "0" and value == "SECTION":
            section_name = pairs[i + 1][1] if i + 1 < len(pairs) else ""
            in_entities = section_name == "ENTITIES"
            i += 2
            continue
        if code == "0" and value == "ENDSEC":
            if current_type:
                entities.append((current_type, current_data))
            current_type = ""
            current_data = []
            in_entities = False
            i += 1
            continue
        if in_entities and code == "0":
            if current_type:
                entities.append((current_type, current_data))
            current_type = value
            current_data = []
        elif in_entities and current_type:
            current_data.append((code, value))
        i += 1

    texts: List[TextItem] = []
    inserts: List[BlockInsert] = []
    last_insert: Optional[BlockInsert] = None

    for entity_type, data in entities:
        layer = first_code(data, "8")
        x = as_float(first_code(data, "10") or None)
        y = as_float(first_code(data, "20") or None)
        if entity_type in {"TEXT", "MTEXT"}:
            raw = " ".join(all_codes(data, "1") + all_codes(data, "3"))
            text = normalize_text(raw)
            if text:
                texts.append(TextItem(str(path), entity_type, layer, text, x, y))
        elif entity_type == "INSERT":
            last_insert = BlockInsert(str(path), first_code(data, "2"), layer, x, y)
            inserts.append(last_insert)
        elif entity_type == "ATTRIB":
            tag_name = normalize_text(first_code(data, "2"))
            value = normalize_text(" ".join(all_codes(data, "1") + all_codes(data, "3")))
            if value:
                texts.append(
                    TextItem(
                        str(path),
                        entity_type,
                        layer,
                        value,
                        x,
                        y,
                        block=last_insert.block if last_insert else "",
                        attrib_tag=tag_name,
                    )
                )
            if last_insert and tag_name:
                last_insert.attributes[tag_name] = value
        elif entity_type == "SEQEND":
            last_insert = None

    return texts, inserts


def parse_with_ezdxf(path: Path) -> Tuple[List[TextItem], List[BlockInsert]]:
    import ezdxf  # type: ignore

    doc = ezdxf.readfile(path)
    msp = doc.modelspace()
    texts: List[TextItem] = []
    inserts: List[BlockInsert] = []
    for entity in msp:
        dxftype = entity.dxftype()
        layer = getattr(entity.dxf, "layer", "")
        if dxftype in {"TEXT", "MTEXT"}:
            raw = entity.plain_text() if dxftype == "MTEXT" else entity.dxf.text
            point = getattr(entity.dxf, "insert", None)
            text = normalize_text(str(raw))
            if text:
                texts.append(
                    TextItem(
                        str(path),
                        dxftype,
                        layer,
                        text,
                        getattr(point, "x", None),
                        getattr(point, "y", None),
                    )
                )
        elif dxftype == "INSERT":
            point = getattr(entity.dxf, "insert", None)
            block = BlockInsert(
                str(path),
                entity.dxf.name,
                layer,
                getattr(point, "x", None),
                getattr(point, "y", None),
            )
            for attrib in entity.attribs:
                tag = normalize_text(attrib.dxf.tag)
                value = normalize_text(attrib.dxf.text)
                block.attributes[tag] = value
                if value:
                    texts.append(
                        TextItem(
                            str(path),
                            "ATTRIB",
                            layer,
                            value,
                            getattr(attrib.dxf.insert, "x", None),
                            getattr(attrib.dxf.insert, "y", None),
                            block=block.block,
                            attrib_tag=tag,
                        )
                    )
            inserts.append(block)
        elif dxftype == "ACAD_TABLE":
            # 很多设计院直接把 I/O 清单 / 火气设备表画成 DWG 原生表格
            # (ACAD_TABLE)，而不是逐条 TEXT，必须单独按单元格取文字。
            point = getattr(entity.dxf, "insert", None)
            try:
                n_rows = entity.dxf.n_rows
                n_cols = entity.dxf.n_cols
            except AttributeError:
                n_rows = n_cols = 0
            for r in range(n_rows):
                for c in range(n_cols):
                    try:
                        cell_text = entity.get_text(r, c)
                    except Exception:
                        cell_text = ""
                    text = normalize_text(str(cell_text or ""))
                    if text:
                        texts.append(
                            TextItem(
                                str(path),
                                "ACAD_TABLE",
                                layer,
                                text,
                                getattr(point, "x", None),
                                getattr(point, "y", None),
                                block=f"TABLE_R{r}C{c}",
                            )
                        )
    return texts, inserts


def parse_dxf(path: Path, encoding: Optional[str] = None) -> Tuple[List[TextItem], List[BlockInsert]]:
    try:
        texts, inserts = parse_with_ezdxf(path)
    except ImportError:
        return parse_ascii_dxf(path, encoding)
    except Exception:
        return parse_ascii_dxf(path, encoding)
    # ezdxf 成功但没读到任何文字/图块，多半是表格(ACAD_TABLE)/OLE 对象
    # 或者编码问题导致内容被跳过，尝试用 ASCII 兜底再解析一次并合并去重。
    if not texts and not inserts:
        try:
            fallback_texts, fallback_inserts = parse_ascii_dxf(path, encoding)
            return fallback_texts, fallback_inserts
        except Exception:
            pass
    return texts, inserts


def find_executable(names: Sequence[str]) -> Optional[str]:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def convert_dwg_to_dxf(path: Path, work_dir: Path) -> Path:
    explicit = os.environ.get("DWG_TO_DXF")
    converter = explicit or find_executable(["ODAFileConverter", "dwg2dxf", "accoreconsole"])
    if not converter:
        raise RuntimeError(
            "Cannot read DWG directly. Install ODA File Converter / LibreDWG dwg2dxf, "
            "or export the drawing as ASCII DXF, then run this tool again."
        )

    input_dir = work_dir / "dwg_in"
    output_dir = work_dir / "dxf_out"
    input_dir.mkdir()
    output_dir.mkdir()
    copied = input_dir / path.name
    shutil.copy2(path, copied)

    exe_name = Path(converter).name.lower()
    if "odafileconverter" in exe_name:
        cmd = [converter, str(input_dir), str(output_dir), "ACAD2018", "DXF", "0", "1"]
    elif "dwg2dxf" in exe_name:
        out = output_dir / f"{path.stem}.dxf"
        cmd = [converter, str(copied), str(out)]
    else:
        raise RuntimeError(
            "AutoCAD accoreconsole automation is environment-specific. Please set "
            "DWG_TO_DXF to a script/command that accepts this file, or export DXF."
        )

    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    matches = list(output_dir.rglob(f"{path.stem}.dxf")) + list(output_dir.rglob(f"{path.stem}.DXF"))
    if not matches:
        matches = list(output_dir.rglob("*.dxf")) + list(output_dir.rglob("*.DXF"))
    if not matches:
        raise RuntimeError(f"DWG conversion finished but no DXF was produced for {path}")
    return matches[0]


def compile_patterns(patterns: Iterable[str]) -> List[re.Pattern]:
    return [re.compile(pattern, re.IGNORECASE) for pattern in patterns]


def text_has_any(text: str, keywords: Iterable[str]) -> bool:
    upper = text.upper()
    return any(keyword.upper() in upper for keyword in keywords)


def guess_io_type(text: str, config: dict) -> str:
    upper = text.upper()
    for io_type, keywords in config["io_signal_keywords"].items():
        if any(keyword.upper() in upper for keyword in keywords):
            return io_type
    return ""


def guess_io_type_from_tag(tag: str, config: dict) -> str:
    """当图纸文字里完全没写 AI/AO/DI/DO 时，用位号的 ISA 功能字母兜底推断。
    例如 XV-1201 -> DO, PT-2001 -> AI, LSH-3001 -> DI。按最长前缀优先匹配，
    避免 "PT" 误吃到以 "P" 开头但含 "T" 的其它组合。
    """
    fallback = config.get("isa_tag_io_fallback", {})
    if not fallback or not tag:
        return ""
    letters = re.sub(r"[^A-Za-z]", "", tag).upper()
    if not letters:
        return ""
    for length in range(min(len(letters), 5), 0, -1):
        prefix = letters[:length]
        if prefix in fallback and fallback[prefix]:
            return fallback[prefix]
    return ""


def find_tag(text: str, patterns: Sequence[re.Pattern]) -> str:
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            return match.groupdict().get("tag") or match.group(0)
    return ""


def extract_findings(
    source: Path,
    texts: List[TextItem],
    inserts: List[BlockInsert],
    config: dict,
) -> List[Finding]:
    findings: List[Finding] = []
    fg_tag_patterns = compile_patterns(config["fire_gas_tag_regex"])
    io_row_patterns = compile_patterns(config["io_row_regex"])
    inst_patterns = compile_patterns(config["instrument_tag_regex"])
    fg_keywords = config["fire_gas_keywords"]

    seen_fg = set()
    for insert in inserts:
        combined = " ".join([insert.block, insert.layer] + list(insert.attributes.values()))
        if text_has_any(combined, fg_keywords) or find_tag(combined, fg_tag_patterns):
            tag = (
                insert.attributes.get("TAG")
                or insert.attributes.get("TAG_NO")
                or insert.attributes.get("位号")
                or find_tag(combined, fg_tag_patterns)
                or insert.block
            )
            key = (str(source), "tag", tag.upper()) if tag else (str(source), "xy", insert.x, insert.y, insert.block)
            if key not in seen_fg:
                seen_fg.add(key)
                findings.append(
                    Finding(
                        str(source),
                        "F&G",
                        tag,
                        description="; ".join(f"{k}={v}" for k, v in insert.attributes.items()),
                        layer=insert.layer,
                        block=insert.block,
                        x=insert.x,
                        y=insert.y,
                        evidence=combined[:300],
                    )
                )

    for item in texts:
        if text_has_any(" ".join([item.layer, item.block, item.attrib_tag, item.text]), fg_keywords):
            tag = find_tag(item.text, fg_tag_patterns) or find_tag(item.block, fg_tag_patterns) or item.text[:80]
            key = (str(source), "tag", tag.upper()) if tag else (str(source), "xy", item.x, item.y, item.layer)
            if key not in seen_fg:
                seen_fg.add(key)
                findings.append(
                    Finding(
                        str(source),
                        "F&G",
                        tag,
                        description=item.text,
                        layer=item.layer,
                        block=item.block,
                        x=item.x,
                        y=item.y,
                        evidence=item.text[:300],
                    )
                )

    joined_lines = [item.text for item in texts if item.text]
    joined_lines.extend(
        " ".join([insert.block] + [f"{k} {v}" for k, v in insert.attributes.items()])
        for insert in inserts
    )

    seen_io = set()
    for line in joined_lines:
        for pattern in io_row_patterns:
            for match in pattern.finditer(line):
                gd = match.groupdict()
                io_type = gd.get("io_type", "").upper()
                tag = gd.get("tag", "").strip()
                key = (str(source), tag, io_type)
                if tag and io_type and key not in seen_io:
                    seen_io.add(key)
                    findings.append(
                        Finding(
                            str(source),
                            "I/O",
                            tag,
                            io_type=io_type,
                            description=line[:200],
                            evidence=match.group(0)[:300],
                        )
                    )

        io_type = guess_io_type(line, config)
        if io_type:
            tag = find_tag(line, inst_patterns)
            key = (str(source), tag, io_type)
            if tag and key not in seen_io:
                seen_io.add(key)
                findings.append(
                    Finding(
                        str(source),
                        "I/O",
                        tag,
                        io_type=io_type,
                        description=line[:200],
                        evidence=line[:300],
                    )
                )

    if config.get("enable_isa_fallback", True):
        # P&ID 图纸本身通常不会写 "AI/AO/DI/DO" 字样，信号类型要么在单独的
        # I/O 清单里，要么只能靠位号功能代号推断。这里对前两轮完全没有命中
        # 任何信号类型的位号做兜底分类，并在 evidence 里注明是推断结果，
        # 方便人工核对，不与前两轮已确认的信号类型混淆。
        confirmed_tags = {tag.upper() for _src, tag, _io in seen_io}
        candidate_tags: Dict[str, str] = {}
        for pattern in inst_patterns:
            for line in joined_lines:
                for match in pattern.finditer(line):
                    tag = (match.groupdict().get("tag") or match.group(0)).strip()
                    if tag and tag.upper() not in candidate_tags:
                        candidate_tags[tag.upper()] = tag
        for tag_upper, tag in candidate_tags.items():
            if tag_upper in confirmed_tags:
                continue
            io_type = guess_io_type_from_tag(tag, config)
            key = (str(source), tag, io_type)
            if io_type and key not in seen_io:
                seen_io.add(key)
                findings.append(
                    Finding(
                        str(source),
                        "I/O",
                        tag,
                        io_type=io_type,
                        description=f"[ISA功能代号推断，建议人工核对] {tag}",
                        evidence="isa_tag_io_fallback",
                    )
                )

    return findings


def iter_input_files(paths: Sequence[Path]) -> List[Path]:
    files: List[Path] = []
    for path in paths:
        if path.is_dir():
            files.extend(sorted(p for p in path.rglob("*") if p.suffix.lower() in {".dwg", ".dxf"}))
        elif path.suffix.lower() in {".dwg", ".dxf"}:
            files.append(path)
    return files


def write_csv(path: Path, rows: Sequence[dict], fieldnames: Sequence[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def write_excel(path: Path, sheets: Dict[str, Tuple[Sequence[dict], Sequence[str]]]) -> bool:
    try:
        from openpyxl import Workbook  # type: ignore
    except ImportError:
        print(
            "提示: 未安装 openpyxl，跳过生成 .xlsx（仍会输出 .csv）。"
            "如需 Excel 报表，请运行: pip install openpyxl",
            file=sys.stderr,
        )
        return False
    wb = Workbook()
    default = wb.active
    wb.remove(default)
    for sheet_name, (rows, headers) in sheets.items():
        ws = wb.create_sheet(sheet_name[:31])
        ws.append(list(headers))
        for row in rows:
            ws.append([row.get(header, "") for header in headers])
        for column in ws.columns:
            max_len = max(len(str(cell.value or "")) for cell in column)
            ws.column_dimensions[column[0].column_letter].width = min(max(max_len + 2, 10), 60)
    wb.save(path)
    return True


def build_reports(findings: Sequence[Finding], unique_tags: bool) -> Tuple[List[dict], List[dict]]:
    detail_rows = [
        {
            "source": f.source,
            "category": f.category,
            "tag": f.tag,
            "io_type": f.io_type,
            "description": f.description,
            "layer": f.layer,
            "block": f.block,
            "x": "" if f.x is None else f"{f.x:.3f}",
            "y": "" if f.y is None else f"{f.y:.3f}",
            "evidence": f.evidence,
        }
        for f in findings
    ]

    if unique_tags:
        counter_keys = {(f.source, f.category, f.io_type, f.tag) for f in findings}
        counter = Counter((source, category, io_type) for source, category, io_type, _tag in counter_keys)
    else:
        counter = Counter((f.source, f.category, f.io_type) for f in findings)

    summary_rows = []
    by_source = defaultdict(Counter)
    for (source, category, io_type), count in counter.items():
        key = f"{category}_{io_type}" if io_type else category
        by_source[source][key] += count
    for source, counts in sorted(by_source.items()):
        row = {
            "source": source,
            "F&G": counts.get("F&G", 0),
            "AI": counts.get("I/O_AI", 0),
            "AO": counts.get("I/O_AO", 0),
            "DI": counts.get("I/O_DI", 0),
            "DO": counts.get("I/O_DO", 0),
        }
        row["I/O_total"] = row["AI"] + row["AO"] + row["DI"] + row["DO"]
        summary_rows.append(row)
    return summary_rows, detail_rows


def process_file(path: Path, config: dict, temp_root: Path, encoding: Optional[str] = None) -> List[Finding]:
    actual = path
    if path.suffix.lower() == ".dwg":
        actual = convert_dwg_to_dxf(path, temp_root / path.stem)
    texts, inserts = parse_dxf(actual, encoding)
    return extract_findings(path, texts, inserts, config)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Count F&G devices and AI/AO/DI/DO I/O points from DWG/DXF drawings."
    )
    parser.add_argument("inputs", nargs="*", type=Path, help="DWG/DXF files or folders")
    parser.add_argument("-o", "--out-dir", type=Path, default=Path("point_count_output"), help="report folder")
    parser.add_argument("-c", "--config", type=Path, help="JSON config with project-specific keywords/regex")
    parser.add_argument("--keep-duplicates", action="store_true", help="summary counts every hit instead of unique tags")
    parser.add_argument(
        "--encoding",
        help="强制指定 ASCII DXF 文本编码 (如 gb18030/utf-8)，不指定则自动依次尝试 utf-8/gb18030/gbk/big5",
    )
    parser.add_argument(
        "--no-isa-fallback",
        action="store_true",
        help="关闭基于位号功能代号(如 XV/PT/LSH)的 I/O 类型兜底推断，只统计图纸上明确写出信号类型的点",
    )
    parser.add_argument(
        "--dump-config",
        type=Path,
        help="把当前默认关键词/正则/ISA映射配置导出为 JSON 模板到指定路径后退出，方便按项目定制",
    )
    args = parser.parse_args(argv)

    if args.dump_config:
        args.dump_config.write_text(
            json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"默认配置已导出到 {args.dump_config.resolve()}，可编辑后通过 -c 使用")
        return 0

    if not args.inputs:
        parser.error("需要至少一个 DWG/DXF 文件或文件夹路径 (未使用 --dump-config 时)")

    config = load_config(args.config)
    if args.no_isa_fallback:
        config["enable_isa_fallback"] = False
    files = iter_input_files(args.inputs)
    if not files:
        print("No DWG/DXF files found.", file=sys.stderr)
        return 2

    args.out_dir.mkdir(parents=True, exist_ok=True)
    all_findings: List[Finding] = []
    failures: List[Tuple[Path, str]] = []
    with tempfile.TemporaryDirectory(prefix="pid_point_counter_") as tmp:
        temp_root = Path(tmp)
        for file_path in files:
            try:
                all_findings.extend(process_file(file_path, config, temp_root, args.encoding))
                print(f"OK  {file_path}")
            except Exception as exc:
                failures.append((file_path, str(exc)))
                print(f"ERR {file_path}: {exc}", file=sys.stderr)

    summary_rows, detail_rows = build_reports(
        all_findings,
        unique_tags=bool(config.get("summary_only_unique_tags", True)) and not args.keep_duplicates,
    )
    summary_headers = ["source", "F&G", "AI", "AO", "DI", "DO", "I/O_total"]
    detail_headers = [
        "source",
        "category",
        "tag",
        "io_type",
        "description",
        "layer",
        "block",
        "x",
        "y",
        "evidence",
    ]
    write_csv(args.out_dir / "summary.csv", summary_rows, summary_headers)
    write_csv(args.out_dir / "details.csv", detail_rows, detail_headers)
    write_excel(
        args.out_dir / "point_count.xlsx",
        {
            "summary": (summary_rows, summary_headers),
            "details": (detail_rows, detail_headers),
        },
    )

    if failures:
        fail_rows = [{"source": str(path), "error": error} for path, error in failures]
        write_csv(args.out_dir / "failures.csv", fail_rows, ["source", "error"])

    print(f"\nSummary rows: {len(summary_rows)}")
    print(f"Detail rows:  {len(detail_rows)}")
    print(f"Reports:      {args.out_dir.resolve()}")
    if failures:
        print(f"Failures:     {len(failures)} (see failures.csv)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

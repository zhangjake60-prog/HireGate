"""Read Day 1 Markdown as JSON lines. Never writes to the job store."""

import argparse
import json
from pathlib import Path
import re

from .config import ROOT

MARKER = re.compile(r"(?m)^[ \t]*<<<JD正文(开始|结束)>>>[ \t]*(?:\r?\n|\Z)")
JD_HEADING = re.compile(
    r"(?im)^#{1,6}\s*(?:[一二三四五六七八九十]+[、.．\s]+)?"
    r"(?:JD[ \t_#-]*\d+|岗位[ \t_#-]*\d+|\d+[.)、 ])"
)
BOUNDARY = re.compile(
    r"(?im)^(?:#{1,6}\s*(?:[一二三四五六七八九十]+[、.．\s]+)?"
    r"(?:JD[ \t_#-]*\d+|岗位[ \t_#-]*\d+|\d+[.)、 ])|---+[ \t]*\r?$)"
)
HEADING = re.compile(r"(?m)^#{1,6}\s+")
HR_LINE = re.compile(r"(?m)^---+[ \t]*\r?$")
LIST_PREFIX = re.compile(r"^[ \t]*(?:[-*+]\s+)?")
PAREN_HINT = re.compile(r"（[^（）]*）|\([^()]*\)")
BLIND = re.compile(r"盲标|人工|跟进|必须看|意愿|理由|原因|判定|优先级|标签|结论|blind", re.I)


def normalize_key(raw: str) -> str:
    key = raw.strip().strip("*").strip()
    prev = None
    stripped = key
    while stripped != prev:
        prev = stripped
        stripped = PAREN_HINT.sub("", stripped).strip()
    stripped = stripped.strip("*").strip()
    return stripped or key


def split_field(line: str) -> tuple[str, str] | None:
    s = LIST_PREFIX.sub("", line).strip()
    if not s or s[0] in ("#", ">", "|"):
        return None
    depth = 0
    sep = -1
    for idx, ch in enumerate(s):
        if ch in "（(":
            depth += 1
        elif ch in "）)":
            if depth > 0:
                depth -= 1
        elif ch in "：:" and depth == 0:
            sep = idx
            break
    if sep <= 0:
        return None
    raw_key = s[:sep]
    value = s[sep + 1:].strip().removeprefix("**").strip()
    key = normalize_key(raw_key)
    if not key or len(key) > 80:
        return None
    if key.lower() in ("http", "https") and value.startswith("//"):
        return None
    return key, value


def read_fields(metadata: str) -> tuple[dict, dict]:
    fields, blind = {}, {}
    in_blind = False
    for line in metadata.splitlines():
        if line.lstrip().startswith("#"):
            in_blind = bool(BLIND.search(line))
            continue
        parsed = split_field(line)
        if not parsed:
            continue
        key, value = parsed
        if key in fields:
            old = fields[key]
            value = [*old, value] if isinstance(old, list) else [old, value]
        fields[key] = value
        if in_blind or BLIND.search(key):
            blind[key] = value
    return fields, blind


def _first_jd_start(preamble: str) -> int:
    headings = list(JD_HEADING.finditer(preamble))
    if headings:
        return headings[-1].start()
    if HEADING.search(preamble):
        dividers = list(HR_LINE.finditer(preamble))
        if dividers:
            return dividers[-1].end()
    return 0


def _trim_before(before: str) -> str:
    headings = list(JD_HEADING.finditer(before))
    if headings:
        return before[headings[-1].start():]
    return before


def parse_jds(path: Path) -> list[dict]:
    # read_text() would translate CRLF. Only the marker lines are excluded.
    text = path.read_bytes().decode("utf-8-sig")
    markers = list(MARKER.finditer(text))
    if not markers or len(markers) % 2 or any(
        m[1] != ("开始" if i % 2 == 0 else "结束") for i, m in enumerate(markers)
    ):
        raise ValueError("JD 正文标记缺失、嵌套或顺序错误，请逐条核对开始和结束行")

    records = []
    start = _first_jd_start(text[:markers[0].start()])
    for i in range(0, len(markers), 2):
        left, right = markers[i:i + 2]
        end = len(text)
        if i + 2 < len(markers):
            next_left = markers[i + 2]
            boundary = BOUNDARY.search(text, right.end(), next_left.start())
            if boundary:
                end = boundary.start()
            else:
                # Without headings, fields precede each body unless the first body
                # starts the file and the sample uses trailing annotations.
                end = right.end() if text[start:markers[0].start()].strip() else next_left.start()
        before = _trim_before(text[start:left.start()])
        after = text[right.end():end]
        fields, blind = read_fields(before + "\n" + after)
        records.append({"jd_text": text[left.end():right.start()], "fields": fields,
                        "blind_labels": blind, "raw_before": before, "raw_after": after})
        start = end
    return records


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("file", nargs="?", type=Path, default=ROOT / "day1_jds_10.md")
    args = cli.parse_args()
    try:
        rows = parse_jds(args.file)
    except (OSError, ValueError) as exc:
        cli.error(str(exc))
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    main()

"""Read Day 1 Markdown as JSON lines. Never writes to the job store."""

import argparse
import json
from pathlib import Path
import re

from .config import ROOT

MARKER = re.compile(r"(?m)^[ \t]*<<<JD正文(开始|结束)>>>[ \t]*(?:\r?\n|\Z)")
BOUNDARY = re.compile(
    r"(?im)^(?:#{1,6}\s*(?:JD[ \t_#-]*\d+|岗位[ \t#-]*\d+|\d+[.)、 ])|---+[ \t]*\r?$)"
)
FIELD = re.compile(r"^[ \t]*(?:[-*+]\s+)?(?:\*\*)?([^：:\r\n]{1,80}?)(?:\*\*)?[：:](.*)$")
BLIND = re.compile(r"盲标|人工|跟进|必须看|意愿|理由|原因|判定|优先级|标签|blind", re.I)


def read_fields(metadata: str) -> tuple[dict, dict]:
    fields, blind = {}, {}
    in_blind = False
    for line in metadata.splitlines():
        if line.startswith("#"):
            in_blind = bool(BLIND.search(line))
            continue
        match = FIELD.match(line)
        if not match:
            continue
        key, value = match.groups()
        key = key.strip()
        value = value.removeprefix("**").strip()
        if key in fields:
            old = fields[key]
            value = [*old, value] if isinstance(old, list) else [old, value]
        fields[key] = value
        if in_blind or BLIND.search(key):
            blind[key] = value
    return fields, blind


def parse_jds(path: Path) -> list[dict]:
    # read_text() would translate CRLF. Only the marker lines are excluded.
    text = path.read_bytes().decode("utf-8-sig")
    markers = list(MARKER.finditer(text))
    if not markers or len(markers) % 2 or any(
        m[1] != ("开始" if i % 2 == 0 else "结束") for i, m in enumerate(markers)
    ):
        raise ValueError("JD 正文标记缺失、嵌套或顺序错误，请逐条核对开始和结束行")

    records = []
    start = 0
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
                end = right.end() if text[:markers[0].start()].strip() else next_left.start()
        before, after = text[start:left.start()], text[right.end():end]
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

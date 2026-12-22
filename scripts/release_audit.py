"""Offline release check for the working tree and the Git index. Never echo matching text."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

PATTERNS = {
    "secret/id": re.compile(r"sk-[A-Za-z0-9_-]{10,}|(?:cli_|ou_|bascn)[A-Za-z0-9_-]{8,}|(?i:Bearer)[ \t]+[A-Za-z0-9_-]{20,}"),
    "local path": re.compile(r"/Users/[a-zA-Z0-9_][a-zA-Z0-9_.-]*"),
    "phone": re.compile(r"(?<![A-Za-z0-9])(?:(?:\+?86[- ]?)?1[3-9]\d[- ]?\d{4}[- ]?\d{4}|"
                        r"0[1-9]\d{1,2}[- ]?\d{7,8}|\+\d{1,3}[- ]?\(?\d{2,4}\)?[- ]?\d{3,4}[- ]?\d{4})(?![A-Za-z0-9])"),
    "email": re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
}
PLACEHOLDER = re.compile(r"(?:Bearer\s+|sk-|cli_|ou_|bascn)?(?:REPLACE_WITH_|YOUR_|PLACEHOLDER_)", re.I)
# Exempt known mock strings only under tests/. A real credential in a test still fails.
FIXTURE = re.compile(
    r"13(?:0{9}|9(?:87654321|12345678)|800138000)|ou_(?:owner|stranger)|/Users/(?:person|test)|"
    r"[\w.+-]+@(?:example\.(?:org|net|com)|[\w.-]+\.invalid)|hr@secret\.com|"
    r"(?:Bearer\s+|sk-|cli_|ou_|bascn)(?:test|fake|mock|dummy)[\w-]*", re.I
)


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], stderr=subprocess.PIPE)


def names(root, *args):
    return {os.fsdecode(raw) for raw in git(root, *args, "-z").split(b"\0") if raw}


def forbidden(path):
    name = path.name
    return (name in {".env", "api.token", ".DS_Store", "day1_jds_10.md", "target_30_jobs.md"}
            or (name.startswith(".env.") and name != ".env.example")
            or name.endswith((".sqlite3", ".sqlite3-shm", ".sqlite3-wal"))
            or "data" in path.parts[:-1])


def violations(path, line, binary):
    for kind, regex in PATTERNS.items():
        for hit in regex.finditer(line):
            value = hit[0]
            if kind == "secret/id" and PLACEHOLDER.match(value):
                continue
            if path.parts[0] == "tests" and FIXTURE.fullmatch(value):
                continue
            # Encoded binary streams can contain email-shaped substrings inside larger tokens.
            if binary and kind == "email" and not re.match(r"""$|[\x00\s"'<>(),;\ufffd]""", line[hit.end():]):
                continue
            yield kind


def audit(root, include_untracked=False):
    tracked = names(root, "ls-files")
    staged = names(root, "diff", "--cached", "--name-only", "--diff-filter=ACMRT")
    extra = names(root, "ls-files", "--others", "--exclude-standard") if include_untracked else set()
    findings = []
    scanned = 0
    for name in sorted(tracked | staged | extra):
        path = Path(name)
        if forbidden(path):
            findings.append(f"{name}:1 forbidden file")
            continue
        file = root / path
        versions = {}
        if file.is_symlink():
            versions["worktree"] = os.fsencode(os.readlink(file))
        elif file.is_file():
            versions["worktree"] = file.read_bytes()
        # A local edit or deletion can hide a secret already staged for the next commit.
        if name in staged or not versions:
            blob = git(root, "show", ":" + name)
            if blob != versions.get("worktree"):
                versions["index"] = blob
        for source, blob in versions.items():
            binary = b"\0" in blob
            for number, line in enumerate(blob.splitlines(), 1):
                scanned += 1
                for kind in violations(path, line.decode("utf-8", "replace"), binary):
                    findings.append(f"{name}:{number} {kind} [{source}]")

    for finding in findings:
        print(finding)
    result = "FAIL" if findings else "PASS"
    print(f"release_audit={result} tracked={len(tracked)} staged={len(staged)} "
          f"untracked_scanned={len(extra)} scanned_lines={scanned} violations={len(findings)}")
    return int(bool(findings))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--include-untracked", action="store_true", help="Also scan non-ignored files before staging")
    args = cli.parse_args()
    try:
        root = Path(os.fsdecode(git(Path.cwd(), "rev-parse", "--show-toplevel").rstrip(b"\n")))
        return audit(root, args.include_untracked)
    except (OSError, subprocess.CalledProcessError):
        print("release_audit=FAIL unable to read repository or file", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

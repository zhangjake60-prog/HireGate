#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "用法：$0 <CHROME_EXTENSION_ID> [--target-dir <目录>]" >&2
}

EXTENSION_ID=""
TARGET_DIR="$HOME/Library/Application Support/Google/Chrome/NativeMessagingHosts"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target-dir)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "错误：--target-dir 需要提供目标目录路径" >&2
        usage
        exit 1
      fi
      TARGET_DIR="$2"
      shift 2
      ;;
    --target-dir=*)
      TARGET_DIR="${1#*=}"
      if [[ -z "$TARGET_DIR" ]]; then
        echo "错误：--target-dir 需要提供目标目录路径" >&2
        usage
        exit 1
      fi
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "错误：未知参数 $1" >&2
      usage
      exit 1
      ;;
    *)
      if [[ -n "$EXTENSION_ID" ]]; then
        echo "错误：多余的位置参数 $1" >&2
        usage
        exit 1
      fi
      EXTENSION_ID="$1"
      shift
      ;;
  esac
done

if [[ -z "$EXTENSION_ID" ]]; then
  echo "错误：请提供 32 位 Chrome 扩展 ID" >&2
  usage
  exit 1
fi

if [[ ! "$EXTENSION_ID" =~ ^[a-p]{32}$ ]]; then
  echo "错误：Chrome 扩展 ID 必须为 32 位小写字母（a-p），当前值：$EXTENSION_ID" >&2
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
BRIDGE_SCRIPT="$REPO_ROOT/scripts/native_bridge.py"

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "错误：未找到可执行的虚拟环境 Python：$PYTHON_BIN" >&2
  exit 1
fi

if [[ ! -f "$BRIDGE_SCRIPT" ]]; then
  echo "错误：未找到 Native Messaging 宿主脚本：$BRIDGE_SCRIPT" >&2
  exit 1
fi

chmod +x "$BRIDGE_SCRIPT"

CHECK_OUTPUT="$("$BRIDGE_SCRIPT" --check-env)"
"$PYTHON_BIN" -c '
import json, os, sys
payload = json.loads(sys.argv[1])
expected = sys.argv[2]
actual = payload.get("python", "")
if not payload.get("ok") or (
    actual != expected and os.path.realpath(actual) != os.path.realpath(expected)
):
    raise SystemExit(f"环境自检失败：期望 Python={expected}，实际={actual}")
' "$CHECK_OUTPUT" "$PYTHON_BIN"

mkdir -p "$TARGET_DIR"
MANIFEST_PATH="$TARGET_DIR/com.hiregate.bridge.json"

"$PYTHON_BIN" -c '
import json, pathlib, sys
manifest_path = pathlib.Path(sys.argv[1])
bridge_script = sys.argv[2]
extension_id = sys.argv[3]
manifest = {
    "name": "com.hiregate.bridge",
    "description": "HireGate Chrome Native Messaging Bridge",
    "path": bridge_script,
    "type": "stdio",
    "allowed_origins": [f"chrome-extension://{extension_id}/"],
}
manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
' "$MANIFEST_PATH" "$BRIDGE_SCRIPT" "$EXTENSION_ID"

echo "HireGate Chrome Native Messaging Bridge 安装成功："
echo "  配置文件：$MANIFEST_PATH"
echo "  宿主脚本：$BRIDGE_SCRIPT"
echo "  授权来源：chrome-extension://$EXTENSION_ID/"

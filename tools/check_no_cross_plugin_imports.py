#!/usr/bin/env python3
"""零耦合门禁：本插件不得引用其它插件或硬编码其它插件的数据目录。"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

OWN_PLUGIN = "msg_history"


def main(target: str) -> int:
    root = Path(target or ".").resolve()
    offenders = []
    checked = 0

    for path in sorted(root.rglob("*.py")):
        parts = set(path.parts)
        if parts & {".git", "__pycache__", "tests", "tools"}:
            continue
        checked += 1
        text = path.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            offenders.append((path, "syntax error: %s" % exc))
            continue

        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                if name.startswith("astrbot_plugin_"):
                    offenders.append((path, "imports other plugin: %s" % name))

        for match in re.finditer(r"plugin_data/([A-Za-z0-9_]+)", text):
            if match.group(1) != OWN_PLUGIN:
                offenders.append(
                    (path, "hardcodes other plugin data dir: %s" % match.group(1))
                )

    if offenders:
        for path, reason in offenders:
            print("  %s: %s" % (path.relative_to(root), reason))
        print("cross-plugin gate FAILED")
        return 1

    print("零耦合门禁通过（%d 个文件，本插件=%s）" % (checked, OWN_PLUGIN))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "."))

#!/usr/bin/env python3
"""Read selected Python source from a deployed zip without importing it."""
import argparse
import ast
import hashlib
import json
import zipfile
from pathlib import Path

SELECTED = {
    "chatbridge/impl/discord/bot.py",
    "chatbridge/impl/discord/online_rcon.py",
    "chatbridge/impl/discord/wavechat_events.py",
    "chatbridge/impl/mcdr/client.py",
    "chatbridge/impl/mcdr/mcdr_entry.py",
}


def inspect(archive, output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    report = []
    with zipfile.ZipFile(archive) as bundle:
        names = set(bundle.namelist())
        selected = SELECTED | {name for name in names if name.endswith("/bridge_chat.py")}
        for name in sorted(selected & names):
            raw = bundle.read(name)
            text = raw.decode("utf-8-sig")
            tree = ast.parse(text)
            symbols = [{"name": node.name, "line": node.lineno, "end": node.end_lineno}
                       for node in ast.walk(tree)
                       if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))]
            target = output / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            report.append({"file": name, "sha256": hashlib.sha256(raw).hexdigest(),
                           "lines": len(text.splitlines()), "symbols": symbols})
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print("Inspected %d source files without executing deployed code" % len(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    inspect(args.archive, args.out)

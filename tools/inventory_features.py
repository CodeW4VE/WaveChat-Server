#!/usr/bin/env python3
"""Index source locations for the portability audit, without configuration data."""
import argparse
import ast
import hashlib
import json
import re
from pathlib import Path

METHOD = re.compile(r"^\s*(?:public|private|protected)\s+(?:(?:static|final|synchronized|abstract)\s+)*[\w<>\[\], ?]+\s+(\w+)\s*\(")
DEPENDENCIES = re.compile(r"(?:Preset\.|Hubs\.|WaveChatScope\.|docker|BOT_UUID|BOT_HOST|_wcm_igns|_mi_load|_wcu_|_wced_|member_profiles|DISCORD_|WHITELIST|guardian|W4VE_|RCON|rcon|api\.w4ve|mine\.w4ve)")


def inventory(root):
    sources = []
    folders = ("WaveMotes/src", "WaveMotes/backend", "WaveMotes/tools",
               "WaveChat-Server/hub", "WaveChat-Server/piece", "WaveChat-Server/tools",
               "ChatBridgeCustom/chatbridge", "w4ve")
    seen = set()
    for folder in folders:
        for path in sorted((root / folder).rglob("*")):
            if path.suffix not in (".py", ".java") or not path.is_file():
                continue
            relative = path.relative_to(root)
            if any(p in ("build", ".git", "__pycache__", ".venv", "node_modules") for p in relative.parts):
                continue
            if relative.as_posix() in seen:
                continue
            seen.add(relative.as_posix())
            raw = path.read_bytes()
            text = raw.decode("utf-8-sig")
            symbols, routes = [], []
            if path.suffix == ".py":
                tree = ast.parse(text)
                for node in ast.walk(tree):
                    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        symbols.append({"name": node.name, "line": node.lineno,
                                        "end": node.end_lineno, "kind": type(node).__name__})
                        for decorator in getattr(node, "decorator_list", []):
                            if (isinstance(decorator, ast.Call) and decorator.args
                                    and isinstance(decorator.func, ast.Attribute)
                                    and decorator.func.attr in ("get", "post", "put", "delete", "patch")
                                    and isinstance(decorator.args[0], ast.Constant)):
                                routes.append({"method": decorator.func.attr.upper(),
                                               "path": decorator.args[0].value,
                                               "handler": node.name, "line": node.lineno})
            else:
                for number, line in enumerate(text.splitlines(), 1):
                    found = METHOD.match(line)
                    if found:
                        symbols.append({"name": found.group(1), "line": number,
                                        "kind": "method (heuristic)"})
            dependencies = [{"line": number, "tokens": sorted(set(DEPENDENCIES.findall(line)))}
                            for number, line in enumerate(text.splitlines(), 1)
                            if DEPENDENCIES.search(line)]
            sources.append({"file": relative.as_posix(), "lines": len(text.splitlines()),
                            "sha256": hashlib.sha256(raw).hexdigest(), "symbols": symbols,
                            "routes": routes, "dependency_locations": dependencies})
    return {"schema": 1, "scope": "source index; static matches are not verification",
            "files": sources}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = inventory(args.root)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("Indexed %d source files, %d lines, %d routes" % (
        len(result["files"]), sum(f["lines"] for f in result["files"]),
        sum(len(f["routes"]) for f in result["files"])))

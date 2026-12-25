"""Every route the hub serves to the outside is one the package publishes.

Found on 22-oct: /v2/community/ (what `w4ve join` posts to) was served by the
hub but missing from the package's http routes, so behind the web server
`w4ve http` writes it would have answered 404 to every joining server. A test
that only talks to the hub directly could never see that.
"""
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
# Served by the hub but meant for this machine only (health checks).
LOCAL_ONLY = {"/health", "/ready", "/"}


class PublishedRoutes(unittest.TestCase):
    def test_every_public_prefix_is_in_the_package(self):
        manifest = json.loads((ROOT / "piece/w4ve.json").read_text(encoding="utf-8"))
        published = [c["path"] for c in manifest["components"] if c.get("kind") == "http"]
        served = set()
        for source in (ROOT / "hub").glob("*.py"):
            text = source.read_text(encoding="utf-8")
            served.update(re.findall(r'APIRouter\(prefix="(/[^"]+)"\)', text))
            served.update(re.findall(r'@app\.(?:get|post)\("(/[^"]*)"\)', text) if source.name == "main.py" else [])
            served.update(re.findall(r'^API = "(/[^"]+)"', text, re.M))
        served -= LOCAL_ONLY
        missing = sorted(path for path in served
                         if not any((path + "/").startswith(route) or path == route.rstrip("/") for route in published))
        self.assertEqual(missing, [], "served by the hub but not published by the package")


if __name__ == "__main__":
    unittest.main()

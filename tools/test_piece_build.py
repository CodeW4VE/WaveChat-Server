"""Verify that every hub source module survives packing and is declared for install."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from piece.build import companion_metadata, validate_hub_sources


class PieceBuildTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads((ROOT / "piece/w4ve.json").read_text(encoding="utf-8"))

    def test_all_modules_declared(self):
        modules = validate_hub_sources(self.manifest)
        self.assertIn("service/hub/vouch.py", modules)
        self.assertEqual(len(modules), len(set(modules)))

    def test_missing_module_fails_before_build(self):
        self.manifest["components"] = [c for c in self.manifest["components"]
                                       if c.get("file") != "service/hub/vouch.py"]
        with self.assertRaisesRegex(ValueError, "missing=.*vouch"):
            validate_hub_sources(self.manifest)

    def test_version_drift_fails(self):
        self.manifest["version"] = "9.9.9"
        with self.assertRaisesRegex(ValueError, "VERSION"):
            validate_hub_sources(self.manifest)

    def test_wrong_destination_fails(self):
        next(c for c in self.manifest["components"] if c.get("file") == "service/hub/vouch.py")["install_dir"] = "mods"
        with self.assertRaisesRegex(ValueError, "install directory"):
            validate_hub_sources(self.manifest)

    def test_duplicate_module_fails(self):
        module = next(c for c in self.manifest["components"] if c.get("file") == "service/hub/vouch.py")
        self.manifest["components"].append(copy.deepcopy(module))
        with self.assertRaisesRegex(ValueError, "manifest/source mismatch"):
            validate_hub_sources(self.manifest)

    def test_actual_package_contains_only_declared_hub_and_manifest(self):
        with tempfile.TemporaryDirectory(prefix="wavechat-package-check-") as temporary:
            result = subprocess.run([sys.executable, str(ROOT / "piece/build.py"),
                                     "--out", temporary], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            package = Path(temporary) / ("wavechat-server-" + self.manifest["version"] + ".w4ve")
            with zipfile.ZipFile(package) as archive:
                declared = set(validate_hub_sources(self.manifest))
                self.assertEqual(set(archive.namelist()), declared | {"w4ve.json"})
                for name in declared:
                    self.assertEqual(archive.read(name), (ROOT / name[8:]).read_bytes())

    def test_companion_rejects_old_client_only_jar(self):
        with tempfile.TemporaryDirectory() as directory:
            jar = Path(directory) / "legacy.jar"
            with zipfile.ZipFile(jar, "w") as archive:
                archive.writestr("fabric.mod.json", json.dumps({"id": "wavechat", "environment": "client"}))
            with self.assertRaises(ValueError): companion_metadata(jar)

    def test_native_companion_metadata_preserves_its_real_mc_range(self):
        with tempfile.TemporaryDirectory() as directory:
            jar = Path(directory) / "paired.jar"
            metadata = {"id": "wavechat", "environment": "*", "version": "dev+1.21",
                        "entrypoints": {"main": ["xyz.w4ve.wavemotes.WaveMotes"],
                                        "client": ["xyz.w4ve.wavemotes.client.hub.NativeIdentity"]},
                        "depends": {"minecraft": ">=1.21 <1.21.2"}}
            with zipfile.ZipFile(jar, "w") as archive:
                archive.writestr("fabric.mod.json", json.dumps(metadata))
                for name in ("ServerSide", "IdentityBinding", "IdentityProof", "IdentityAnnouncement", "NativeTransport", "NativeHttp"):
                    archive.writestr("xyz/w4ve/wavemotes/server/" + name + ".class", b"fixture-only")
                archive.writestr("xyz/w4ve/wavemotes/client/hub/NativeIdentity.class", b"fixture-only")
            self.assertEqual(companion_metadata(jar), {"mc": ">=1.21 <1.21.2", "version": "dev+1.21"})


if __name__ == "__main__":
    unittest.main()

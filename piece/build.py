#!/usr/bin/env python3
"""Build the `.w4ve` for the WaveChat server half.

The source of truth is `hub/`, not a copy inside `piece/`: a second copy of a
file drifts within a week and nothing tells you. This script gathers, checks
that the manifest and the folder agree, and hands the building to `w4ve pack`.

    python3 piece/build.py                  # -> build/wavechat-server-1.1.0.w4ve
    python3 piece/build.py --client ../WaveMotes/build/libs   # with the jars
"""

import argparse
import ast
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIECE = ROOT / "piece"
W4VE = ROOT.parent / "w4ve" / "w4ve.py"


def companion_metadata(path):
    """Refuse legacy/client-only jars before they become a required server mod."""
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("companion must be a regular jar no larger than 32 MiB")
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo("fabric.mod.json")
        if info.file_size > 16384:
            raise ValueError("companion metadata is too large")
        metadata = json.loads(archive.read(info))
        if not isinstance(metadata, dict) or not isinstance(metadata.get("entrypoints"), dict):
            raise ValueError("invalid companion metadata")
        expected = {"xyz/w4ve/wavemotes/server/" + name + ".class" for name in (
            "ServerSide", "IdentityBinding", "IdentityProof", "IdentityAnnouncement", "NativeTransport", "NativeHttp")}
        expected.add("xyz/w4ve/wavemotes/client/hub/NativeIdentity.class")
        if (metadata.get("id") != "wavechat" or metadata.get("environment") != "*"
                or "xyz.w4ve.wavemotes.WaveMotes" not in metadata.get("entrypoints", {}).get("main", [])
                or "xyz.w4ve.wavemotes.client.hub.NativeIdentity" not in metadata.get("entrypoints", {}).get("client", [])
                or not expected <= set(archive.namelist())):
            raise ValueError("jar does not contain the native paired companion and client")
        mc = metadata.get("depends", {}).get("minecraft")
        import re
        if not isinstance(mc, str) or not re.fullmatch(r"(?:[<>=]*\d+(?:\.\d+){1,3})(?:\s+[<>=]*\d+(?:\.\d+){1,3})*", mc):
            raise ValueError("companion needs an explicit supported Minecraft range")
        version = metadata.get("version")
        if not isinstance(version, str) or not version or len(version) > 128:
            raise ValueError("companion version is missing")
        return {"mc": mc, "version": version}


def validate_hub_sources(manifest, root=ROOT):
    """Every hub module must be installed, not merely present in the zip."""
    root = Path(root).resolve()
    declared = [c["file"] for c in manifest["components"]
                if c.get("kind") == "asset" and c.get("file", "").startswith("service/hub/")]
    expected = {"service/" + p.relative_to(root).as_posix()
                for p in (root / "hub").rglob("*.py") if "__pycache__" not in p.parts}
    if len(set(declared)) != len(declared) or set(declared) != expected:
        raise ValueError("hub manifest/source mismatch: missing=%s unexpected=%s" %
                         (sorted(expected - set(declared)), sorted(set(declared) - expected)))
    for component in manifest["components"]:
        if component.get("file") in declared:
            expected_dir = "w4ve/service/wavechat/" + str(Path(component["file"][8:]).parent).replace("\\", "/")
            if component.get("install_dir") != expected_dir:
                raise ValueError("hub module has incorrect install directory: " + component["file"])
    for name in declared:
        source = root / name.removeprefix("service/")
        if source.is_symlink() or not source.resolve().is_relative_to(root / "hub"):
            raise ValueError("hub source must be an ordinary file inside hub/: " + name)
    tree = ast.parse((root / "hub/main.py").read_text(encoding="utf-8"))
    versions = [ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "VERSION" for t in node.targets)]
    if versions != [manifest["version"]]:
        raise ValueError("hub VERSION must equal package version")
    return declared


def newest_version(jars):
    """The highest `wavechat-<version>+<mc>.jar` in a folder full of them."""
    def parts(jar):
        version = jar.stem.split("+")[0].replace("wavechat-", "")
        out = []
        for piece in version.split("."):
            digits = "".join(c for c in piece if c.isdigit())
            out.append(int(digits) if digits else 0)
        return out
    return max(jars, key=parts).stem.split("+")[0].replace("wavechat-", "")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--client", help="folder with the client jars to carry")
    parser.add_argument("--companion", type=Path, help="native paired WaveChat jar to install on the Fabric server")
    parser.add_argument("--w4ve", default=str(W4VE), help="path to w4ve.py")
    parser.add_argument("--client-version",
                        help="which client version to carry (default: the newest there)")
    parser.add_argument("--out", type=Path, default=ROOT / "build",
                        help="directory for the built package")
    args = parser.parse_args()

    manifest = json.loads((PIECE / "w4ve.json").read_text(encoding="utf-8"))

    try:
        modules = validate_hub_sources(manifest)
    except (ValueError, OSError, KeyError) as exc:
        print("package build refused: %s" % exc, file=sys.stderr)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    staging = tempfile.TemporaryDirectory(prefix="wavechat-piece-", dir=args.out.resolve())
    staging_root = Path(staging.name).resolve()
    if not staging_root.is_relative_to(args.out.resolve()):
        raise ValueError("temporary build directory escapes selected output directory")
    # The only cleanup is the directory generated by tempfile in the chosen
    # output directory; never delete a previous build tree or copy hub config.
    try:
        return build_package(args, manifest, modules, staging_root)
    finally:
        staging.cleanup()


def build_package(args, manifest, modules, work):
    if args.companion:
        try:
            metadata = companion_metadata(args.companion)
        except (ValueError, OSError, KeyError, TypeError, zipfile.BadZipFile):
            print("companion refused: use a native paired WaveChat Fabric jar with an explicit Minecraft range", file=sys.stderr)
            return 1
        (work / "server").mkdir()
        destination = "server/" + args.companion.name
        shutil.copy2(args.companion, work / destination)
        manifest["components"].append({"kind": "mod", "file": destination,
                                       "mc": metadata["mc"], "required": True, "reload": "restart"})
        manifest["guide"][-1] = (
            "Next: w4ve run. W4VE installs the companion and Fabric API and prepares pairing. "
            "After startup, w4ve status shows what still needs attention.")
    for name in modules:
        destination = work / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name.removeprefix("service/"), destination)

    jars = []
    if args.client:
        source = Path(args.client)
        found = [jar for jar in sorted(source.glob("wavechat-*.jar"))
                 if "sources" not in jar.name]
        if not found:
            print("no wavechat-*.jar in %s" % source, file=sys.stderr)
            return 1
        # One version, every Minecraft. `build/libs` keeps every jar ever built
        # there, so taking the lot means shipping eighty of them and letting
        # players download whichever the index happened to name.
        wanted = args.client_version or newest_version(found)
        jars = [jar for jar in found
                if jar.stem.startswith("wavechat-%s+" % wanted)]
        if not jars:
            print("no jar for version %s in %s" % (wanted, source), file=sys.stderr)
            return 1
        print("client version %s" % wanted)
        (work / "client").mkdir()
        for jar in jars:
            shutil.copy2(jar, work / "client" / jar.name)
        # Every jar is carried, not just one: the server runs one Minecraft
        # version and the players do not all run the same one.
        for jar in jars:
            mc = jar.stem.split("+")[-1] if "+" in jar.stem else "*"
            manifest["components"].append({
                "kind": "client", "file": "client/" + jar.name, "mc": mc,
                "reload": "never",
            })

    (work / "w4ve.json").write_text(json.dumps(manifest, indent=2) + "\n",
                                    encoding="utf-8")
    result = subprocess.run([sys.executable, args.w4ve, "pack", str(work),
                             "--out", str(args.out)])
    if result.returncode == 0 and jars:
        print("carrying %d client jar%s" % (len(jars), "s" if len(jars) != 1 else ""))
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())

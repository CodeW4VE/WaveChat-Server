"""QA-only: install the real package, then boot its companion in isolated Fabric.

This harness only operates below the explicitly reserved QA namespace. It never
mounts production directories, publishes a port or enables a container network.
The prepare command creates a fresh disposable world and accepts Minecraft's
EULA for that QA server as part of the authorized integration test.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
import urllib.request

NAMESPACE = Path("/opt/w4ve-portability-qa-20261013")
IMAGE = "ghcr.io/pterodactyl/yolks:java_21"


def workspace(value):
    root = Path(value).resolve()
    if root == NAMESPACE or not root.is_relative_to(NAMESPACE):
        raise ValueError("only a child of the reserved QA namespace is allowed")
    return root


def prepare(args):
    root = workspace(args.root)
    if (root / "community").exists() or (root / ".fabric-qa").exists():
        raise ValueError("refusing to replace an existing QA preparation")
    spec = importlib.util.spec_from_file_location("qa_installer", args.installer)
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    version, _, _ = installer.read_archive(args.runtime)
    installer.install(args.runtime, root / "runtime", root / "bin")
    sys.path.insert(0, str(root / "runtime/releases" / version))
    import w4ve
    import package
    community = root / "community"
    game = community / "server"
    game.mkdir(parents=True)
    with zipfile.ZipFile(args.game) as archive:
        if sum(member.file_size for member in archive.infolist()) > 1024 ** 3:
            raise ValueError("QA game distribution is too large")
        for member in archive.infolist():
            relative = PurePosixPath(member.filename)
            if relative.is_absolute() or ".." in relative.parts or "\\" in member.filename:
                raise ValueError("QA archive path escapes game folder")
            destination = game / member.filename
            if member.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, destination.open("wb") as output:
                    shutil.copyfileobj(source, output)
    (game / "whitelist.json").write_text("[]\n")
    layout = 'plugins=false\n[server]\nkind="server"\nmc="1.21"\nflavor="fabric"\ngame_dir="server"\n'
    if args.bridge:
        layout += '\n[bridge]\nenabled=true\nchat=false\n'
    (community / "w4ve.toml").write_text(layout)
    server = w4ve.Server(community)
    installation = package.Install(args.piece, server)
    actions, problems = installation.plan()
    if problems:
        raise AssertionError("QA package plan failed")
    record = installation.apply(actions)
    installation.commit()
    mods = [action for action in actions if action["kind"] == "mod"]
    if len(mods) != 1:
        raise AssertionError("QA requires one paired companion mod")
    companion = game / mods[0]["dest"]
    with zipfile.ZipFile(args.piece) as archive:
        if hashlib.sha256(companion.read_bytes()).digest() != hashlib.sha256(archive.read(mods[0]["member"])).digest():
            raise AssertionError("installed companion differs from package")
    shutil.copy2(args.fabric_api, game / "mods/fabric-api-0.102.0+1.21.jar")
    if args.bridge:
        with zipfile.ZipFile(args.bridge) as archive:
            metadata = json.loads(archive.read("fabric.mod.json"))
            if (metadata.get("id") != "w4ve-bridge" or metadata.get("environment") != "server"
                    or "xyz/w4ve/bridge/W4VEBridge.class" not in archive.namelist()):
                raise ValueError("QA bridge jar is not the W4VE server adapter")
        shutil.copy2(args.bridge, game / "mods" / args.bridge.name)
    result = w4ve.main(["--dir", str(community), "configure", "wavechat-server",
                       "--set", "native_chat=true", "--set", "public_url=https://qa.example.invalid",
                       "--set", "uploads=false", "--set", "dms=false"])
    if result or not (game / "config/wavechat/w4ve-identity.json").is_file():
        raise AssertionError("QA pairing was not generated")
    properties = {
        "server-ip": "127.0.0.1", "server-port": "25565", "online-mode": "true", "white-list": "true",
        "enable-rcon": "false", "enable-query": "false", "enable-jmx-monitoring": "false",
        "level-name": "qa-world", "level-type": "minecraft:flat", "level-seed": "0",
        "generator-settings": json.dumps({"layers": [{"height": 1, "block": "minecraft:bedrock"},
            {"height": 2, "block": "minecraft:dirt"}, {"height": 1, "block": "minecraft:grass_block"}],
            "biome": "minecraft:plains", "features": False, "lakes": False}, separators=(",", ":")),
        "view-distance": "2", "simulation-distance": "2", "max-players": "1", "allow-nether": "false",
        "generate-structures": "false", "motd": "W4VE isolated QA only", "spawn-protection": "0",
    }
    (game / "server.properties").write_text("".join(key + "=" + value + "\n" for key, value in properties.items()))
    (game / "eula.txt").write_text("# Disposable authorized integration-test server only.\neula=true\n")
    marker = {"schema": 1, "purpose": "w4ve-isolated-fabric-qa", "runtime": version,
              "piece": record["version"], "companion": companion.name,
              "companion_sha256": hashlib.sha256(companion.read_bytes()).hexdigest()}
    if args.bridge:
        marker["bridge"] = {"file": args.bridge.name, "sha256": hashlib.sha256(args.bridge.read_bytes()).hexdigest()}
    (root / ".fabric-qa").write_text(json.dumps(marker, sort_keys=True))
    return {"prepared": True, "companion": companion.name, "signing_credentials": "not printed"}


def run(args):
    root = workspace(args.root)
    marker = json.loads((root / ".fabric-qa").read_text())
    if marker.get("purpose") != "w4ve-isolated-fabric-qa":
        raise ValueError("QA marker does not match")
    game = (root / "community/server").resolve()
    if not game.is_relative_to(root):
        raise ValueError("game directory escapes QA workspace")
    nonce = uuid.uuid4().hex[:12]
    name = "w4ve-fabric-qa-" + nonce
    cid = root / ("container-" + nonce + ".cid")
    log_path = root / ("boot-" + nonce + ".log")
    command = ["docker", "run", "--rm", "-i", "--name", name, "--cidfile", str(cid),
               "--hostname", "w4ve-qa", "--add-host", "w4ve-qa:127.0.0.1",
               "--user", "65534:65534", "--network", "none", "--cap-drop", "ALL",
               "--security-opt", "no-new-privileges", "--read-only", "--memory", "1536m",
               "--memory-swap", "1536m", "--cpus", "1", "--pids-limit", "128",
               "--tmpfs", "/tmp:rw,exec,nosuid,size=256m", "--ulimit", "nofile=4096:4096",
               "-v", str(game) + ":/server:rw", "-w", "/server", "--entrypoint", "java", IMAGE,
               "-Xms256m", "-Xmx1024m", "-Djava.awt.headless=true", "-Duser.home=/tmp",
               "-jar", "fabric-server-launch.jar", "nogui"]
    ready, initialized, paired, invalid = (threading.Event() for _ in range(4))
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, bufsize=1)
    def read():
        with log_path.open("w") as log:
            for line in process.stdout:
                log.write(line)
                log.flush()
                if "[WaveChat] initialised" in line: initialized.set()
                if "W4VE native identity pairing loaded" in line: paired.set()
                if "Done (" in line and "For help" in line: ready.set()
                if "W4VE identity pairing is invalid" in line or "NoClassDefFoundError" in line: invalid.set()
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        deadline, next_status = time.monotonic() + 180, 0
        while time.monotonic() < deadline and process.poll() is None:
            if ready.is_set() or invalid.is_set(): break
            if time.monotonic() >= next_status:
                print(json.dumps({"loading": True, "companion_initialized": initialized.is_set(),
                                  "pairing_loaded": paired.is_set()}), flush=True)
                next_status = time.monotonic() + 15
            ready.wait(0.25)
        if not ready.is_set() or not initialized.is_set() or not paired.is_set() or invalid.is_set():
            raise AssertionError("isolated Fabric boot failed; inspect " + str(log_path))
        process.stdin.write("stop\n")
        process.stdin.flush()
        process.stdin.close()
        if process.wait(timeout=60):
            raise AssertionError("isolated Minecraft did not exit cleanly")
        reader.join(timeout=5)
        if not (game / "qa-world/level.dat").is_file():
            raise AssertionError("the real QA world was not saved")
        return {"minecraft": "1.21", "loader": "0.19.3", "companion_boot": "passed",
                "generated_pairing_load": "passed", "world_save_and_shutdown": "passed", "log": str(log_path),
                "network": "none", "guardian": "not tested", "players_chat_and_gl": "not tested"}
    finally:
        if process.poll() is None and cid.exists():
            container = cid.read_text().strip()
            if len(container) == 64 and all(character in "0123456789abcdef" for character in container):
                subprocess.run(["docker", "stop", "--time", "20", container], capture_output=True, timeout=30)
            try: process.wait(timeout=10)
            except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=5)
        if not process.stdin.closed: process.stdin.close()
        reader.join(timeout=5)
        process.stdout.close()


def export_java(args):
    root = workspace(args.root)
    target = root / "jre-21"
    if target.exists():
        raise ValueError("refusing to overwrite an existing QA Java runtime")
    created = subprocess.run(["docker", "create", "--network", "none", "--entrypoint", "/usr/bin/true", IMAGE],
                             capture_output=True, text=True, check=True, timeout=20)
    container = created.stdout.strip()
    if len(container) != 64 or any(character not in "0123456789abcdef" for character in container):
        raise ValueError("unexpected created container ID")
    try:
        subprocess.run(["docker", "cp", container + ":/opt/java/openjdk", str(target)], check=True, timeout=90)
    finally:
        subprocess.run(["docker", "rm", container], capture_output=True, check=True, timeout=20)
    if not (target / "bin/java").is_file():
        raise AssertionError("cached Java runtime did not export")
    return {"cached_java_export": str(target), "production_mounts": False}


def guardian(args):
    """Run inside the isolated Python container with a read-only QA Java mount."""
    root = workspace(args.root)
    marker = json.loads((root / ".fabric-qa").read_text())
    if marker.get("purpose") != "w4ve-isolated-fabric-qa":
        raise ValueError("QA marker does not match")
    release = root / "runtime/releases" / marker["runtime"]
    community = root / "community"
    sys.path[:0] = [str(release), str(release / "sdk/client")]
    import runtime
    from api import Tokens
    from w4ve_client import W4VE
    token = Tokens(community).issue("qa-guardian-check", "admin")
    client = W4VE(root=community, token=token, timeout=1)
    environment = dict(os.environ)
    environment["PATH"] = "/qa-jre/bin" + os.pathsep + environment.get("PATH", "")
    environment["JAVA_TOOL_OPTIONS"] = "-Xms256m -Xmx1024m -Djava.awt.headless=true -Duser.home=/tmp"
    log_path = root / ("guardian-" + uuid.uuid4().hex[:12] + ".log")
    children = []
    with log_path.open("w") as log:
        process = subprocess.Popen([sys.executable, str(release / "w4ve.py"), "--dir", str(community), "run"],
                                   cwd=community, env=environment, stdin=subprocess.PIPE, stdout=log, stderr=log)
        try:
            deadline, next_status, healthy = time.monotonic() + 180, 0, False
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    status = client.status()
                    processes = {entry["name"]: entry for entry in status.get("processes", [])}
                    server, hub = processes.get("server", {}), processes.get("wavechat-hub", {})
                    with urllib.request.urlopen("http://127.0.0.1:8792/hello", timeout=1) as response:
                        hello = json.loads(response.read(65536))
                    with urllib.request.urlopen("http://127.0.0.1:8792/ready", timeout=1) as response:
                        readiness = json.loads(response.read(65536))
                    healthy = (server.get("owned") is True and server.get("ready") is True
                               and hub.get("owned") is True and hub.get("ready") is True
                               and hello.get("capabilities", {}).get("native_chat") is True
                               and readiness.get("ok") is True
                               and readiness.get("native_chat", {}).get("ready") is True)
                    if healthy:
                        children = [(entry["pid"], runtime.starttime_of(entry["pid"])) for entry in (server, hub)]
                        break
                except Exception:
                    # An API/SDK exception may contain a credential. Preserve
                    # child logs separately and never print raw exceptions here.
                    pass
                if time.monotonic() >= next_status:
                    print(json.dumps({"guardian_loading": True}), flush=True)
                    next_status = time.monotonic() + 15
                time.sleep(0.25)
            if not healthy:
                raise AssertionError("installed guardian/real game/hub did not become ready; inspect " + str(log_path))
            console = (community / "w4ve/run/server.console.log").read_text()
            if "W4VE native identity pairing loaded" not in console or "Done (" not in console:
                raise AssertionError("real companion readiness is absent from the guardian console")
            if marker.get("bridge"):
                source_boot = json.loads((community / "w4ve/run/game-source.json").read_text())["boot"]
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    events = client.game_events()["events"]
                    if any(event["kind"] == "server.started" and event["boot"] == source_boot for event in events):
                        break
                    time.sleep(.1)
                else:
                    raise AssertionError("real Fabric bridge did not publish its startup lifecycle")
            process.terminate()
            if process.wait(timeout=90):
                raise AssertionError("guardian did not exit cleanly")
            if any(runtime.alive(pid, started) for pid, started in children):
                raise AssertionError("guardian left a QA child running")
            if not (community / "server/qa-world/level.dat").is_file():
                raise AssertionError("QA Minecraft world was not saved")
            if marker.get("bridge"):
                from gameevents import GameEvents
                events = GameEvents(community / "w4ve/game/events.sqlite3").poll()["events"]
                events = [event for event in events if event["boot"] == source_boot]
                if [event["kind"] for event in events] != ["server.started", "server.stopping"]:
                    raise AssertionError("real Fabric lifecycle did not flush before guardian shutdown")
            return {"installed_guardian_real_minecraft_hub": "passed", "native_hello_dependency": "passed",
                    "native_http_readiness": "passed",
                    "fabric_local_source_lifecycle": "passed" if marker.get("bridge") else "not included",
                    "graceful_child_shutdown": "passed", "log": str(log_path), "players_chat_and_gl": "not tested"}
        finally:
            if process.poll() is None:
                process.terminate()
                try: process.wait(timeout=90)
                except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=5)
            process.stdin.close()


def upgrade(args):
    root = workspace(args.root)
    marker_path = root / ".fabric-qa"
    marker = json.loads(marker_path.read_text())
    if marker.get("purpose") != "w4ve-isolated-fabric-qa":
        raise ValueError("QA marker does not match")
    community = root / "community"
    game = community / "server"
    identity = game / "config/wavechat/w4ve-identity.json"
    world = game / "qa-world/level.dat"
    pairing_before, world_before = identity.read_bytes(), world.read_bytes()
    release = root / "runtime/releases" / marker["runtime"]
    index = root / "qa-empty-index.json"
    index.write_text('{"schema":1,"pieces":{},"profiles":{}}')
    log_path = root / ("upgrade-" + uuid.uuid4().hex[:12] + ".log")
    with log_path.open("w") as log:
        command = [sys.executable, str(release / "w4ve.py"), "--index", str(index), "--dir", str(community)]
        result = subprocess.run(command + ["install", str(args.piece), "--force"], stdout=log, stderr=log, timeout=60)
        if result.returncode:
            raise AssertionError("QA package upgrade failed; inspect " + str(log_path))
        result = subprocess.run(command + ["configure", "wavechat-server", "--set", "native_chat=true",
                                          "--set", "public_url=https://qa.example.invalid", "--set", "uploads=false",
                                          "--set", "dms=false", "--set", "python_bin=" + sys.executable],
                                stdout=log, stderr=log, timeout=30)
        if result.returncode:
            raise AssertionError("QA package configure failed; inspect " + str(log_path))
    if identity.read_bytes() != pairing_before or world.read_bytes() != world_before:
        raise AssertionError("QA upgrade changed game world or pairing")
    mods = list((game / "mods").glob("wavechat-*.jar"))
    if len(mods) != 1:
        raise AssertionError("QA upgrade did not leave exactly one companion jar")
    marker.update(companion=mods[0].name, companion_sha256=hashlib.sha256(mods[0].read_bytes()).hexdigest())
    marker_path.write_text(json.dumps(marker, sort_keys=True))
    return {"qa_cli_upgrade": "passed", "pairing_and_world_preserved": True, "companion": mods[0].name, "log": str(log_path)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    preparation = modes.add_parser("prepare")
    preparation.add_argument("root", type=Path)
    for field in ("runtime", "installer", "piece", "game", "fabric-api"):
        preparation.add_argument("--" + field, type=Path, required=True)
    preparation.add_argument("--bridge", type=Path, help="optional platform adapter; lifecycle-only QA")
    boot = modes.add_parser("run")
    boot.add_argument("root", type=Path)
    export = modes.add_parser("export-java")
    export.add_argument("root", type=Path)
    stack = modes.add_parser("guardian")
    stack.add_argument("root", type=Path)
    update = modes.add_parser("upgrade")
    update.add_argument("root", type=Path)
    update.add_argument("--piece", type=Path, required=True)
    arguments = parser.parse_args()
    handlers = {"prepare": prepare, "run": run, "export-java": export_java, "guardian": guardian, "upgrade": upgrade}
    print(json.dumps(handlers[arguments.mode](arguments), sort_keys=True))

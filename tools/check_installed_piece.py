#!/usr/bin/env python3
"""Install an actual WaveChat package using a distributed W4VE in a scratch root."""
import argparse
import importlib.util
import json
import os
import hashlib
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile


def check_maintenance(server, guardian, release, hub_parent):
    """Real installed, owned service: settings, pairing, SDK and subprocess CLI."""
    from gameevents import GameEvents
    server.set_setting('wavechat-server', 'capture_game_chat', True)
    service = dict(server.config['services']['wavechat-hub'])
    service['env'] = {**service.get('env', {}), 'W4VE_CAPTURE_CHANNEL': 'general'}
    service['w4ve_events'] = 'chat'
    server.set_service('wavechat-hub', service)
    paired = json.loads(Path(guardian.watched['wavechat-hub'].env['W4VE_PAIRING_CONFIG']).read_text())
    binding = json.dumps([paired['community'], 'wavechat-server', paired['instance'], 'general'], separators=(',', ':'))
    data = (hub_parent / service['env']['W4VE_DATA_DIR']).resolve()
    data.mkdir(parents=True, exist_ok=True)
    cursor = data / 'wavechat-capture.sqlite3'
    with sqlite3.connect(cursor) as db:
        db.execute('CREATE TABLE capture_cursor (binding TEXT PRIMARY KEY,epoch TEXT,cursor INTEGER,gap INTEGER,imported INTEGER,skipped INTEGER)')
        db.execute('INSERT INTO capture_cursor VALUES (?,?,0,1,0,0)', (binding, uuid.uuid4().hex))
    journal = GameEvents(server.root / 'w4ve/game/events.sqlite3', chat=True)
    source = journal.open_source()
    journal.append(source, {'schema': 1, 'boot': source.boot, 'id': uuid.uuid4().hex,
        'sequence': 1, 'kind': 'server.started', 'occurred': int(time.time()), 'data': {}})
    guardian.api.game_events = journal
    environment = {k: v for k, v in os.environ.items() if not k.startswith('W4VE_')}

    def command(action, *options):
        result = subprocess.run([sys.executable, str(release / 'w4ve.py'), '--dir', str(server.root),
            'exec-service', '--python-module', 'hub.game_capture', 'wavechat-hub', '--', action, *options],
            cwd=server.root, env=environment, capture_output=True, text=True, timeout=15)
        if result.returncode:
            raise AssertionError('installed owned-service maintenance failed: ' + action)
        payload = json.loads(result.stdout)
        if payload.get('ok') is not True:
            raise AssertionError('installed maintenance returned a failure')
        return payload['result']

    assert command('status')['gap'] == 1
    assert command('doctor')['healthy'] is False
    import w4ve
    assert w4ve.diagnose_service(server, 'wavechat-hub', service) == 'requires attention'
    registry = server.root / 'w4ve/api-tokens.json'
    registry_before = registry.read_bytes()
    plan = command('preview')
    assert plan['checkpoint']['tail'] == 1
    assert command('apply', '--plan', plan['id'], '--accept-history-loss')['applied']
    assert command('status')['gap'] == 0
    assert command('doctor')['healthy'] is True
    assert w4ve.diagnose_service(server, 'wavechat-hub', service) == 'healthy'
    assert registry.read_bytes() == registry_before
    assert command('apply', '--plan', plan['id'], '--accept-history-loss')['duplicate']
    with sqlite3.connect(cursor) as db:
        assert db.execute('SELECT COUNT(*) FROM capture_recovery_log').fetchone()[0] == 1
    print('installed owned-service status/doctor/preview/apply/retry passed')


def check(runtime_archive, installer_path, piece_path, core_tests=None, authority_tests=None, transport_tests=None, filter_tests=None, live_tests=None, context_tests=None, capture_tests=None):
    spec = importlib.util.spec_from_file_location("runtime_install", installer_path)
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    with tempfile.TemporaryDirectory(prefix="wavechat-installed-check-") as scratch:
        scratch = Path(scratch)
        version, _, _ = installer.read_archive(runtime_archive)
        prefix = scratch / "runtime"
        installer.install(runtime_archive, prefix, scratch / "bin")
        release = prefix / "releases" / version
        sys.path.insert(0, str(release))
        import w4ve
        import package
        root = scratch / "server"
        root.mkdir()
        (root / "w4ve.toml").write_text('[server]\nkind = "server"\nmc = "1.21"\ngame_dir = "."\n')
        (root / "whitelist.json").write_text("[]")
        server = w4ve.Server(root)
        installation = package.Install(piece_path, server)
        actions, problems = installation.plan()
        if problems:
            raise AssertionError("piece plan refused: " + repr(problems))
        record = installation.apply(actions)
        installation.commit()
        companion = [action for action in actions if action["kind"] == "mod" and action["component"].get("required")]
        if companion:
            with zipfile.ZipFile(piece_path) as archive:
                for action in companion:
                    installed = root / action["dest"]
                    if (not installed.is_file()
                            or hashlib.sha256(installed.read_bytes()).digest() != hashlib.sha256(archive.read(action["member"])).digest()):
                        raise AssertionError("paired companion jar did not install byte-for-byte")
            # The example jar's upper bound is read from Fabric metadata by the builder.
            _, refused = installation.plan(mc="99.0")
            if not any("requires a server mod" in problem for problem in refused):
                raise AssertionError("required companion allowed an unsupported Minecraft version")
        hub_parent = root / "w4ve/service/wavechat"
        vouch = hub_parent / "hub/vouch.py"
        if not vouch.is_file() or "w4ve/service/wavechat/hub/vouch.py" not in record["files"]:
            raise AssertionError("vouch module did not install")
        code = (
            "import sys; sys.path.insert(0, " + repr(str(hub_parent)) + ");"
            "from hub import main, vouch; from fastapi.testclient import TestClient;"
            "api=TestClient(main.app); hello=api.get('/hello').json();"
            "assert hello['version']==" + repr(record["version"]) + ";"
            "assert not hello['capabilities']['music']; assert not hello['capabilities']['discord'];"
            "assert api.get('/health').json()['ok'];"
            "assert api.get('/v1/api/upload/health').status_code==200;"
            "assert api.get('/v1/api/music/health').status_code==404;"
            "print('installed hub routes passed')"
        )
        environment = {k: v for k, v in os.environ.items() if not k.startswith("W4VE_")}
        environment.update(W4VE_SERVER_ROOT=str(root), W4VE_DATA_DIR=str(root / "data"),
                           W4VE_WHITELIST_PATH="whitelist.json", W4VE_PUBLIC_URL="https://chat.example.com",
                           W4VE_MUSIC="false")
        result = subprocess.run([sys.executable, "-c", code], cwd=scratch, env=environment,
                                capture_output=True, text=True, timeout=25)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)
        # Obtain SDK/path/credential from the installed runtime's declaration,
        # rather than constructing a second manual environment in the test.
        import runtime
        server.set_setting("wavechat-server", "python_bin", sys.executable)
        configured = w4ve.main(["--dir", str(root), "configure", "wavechat-server",
                                "--set", "native_chat=true", "--set", "public_url=https://chat.example.com"])
        if configured:
            raise AssertionError("installed configure refused pairing")
        server = w4ve.Server(root)
        guardian, _ = w4ve.runtime_pieces(server, runtime)
        managed = guardian.watched["wavechat-hub"]
        if managed.health != "http://127.0.0.1:8792/ready":
            raise AssertionError("installed guardian must supervise readiness, not liveness")
        if (managed.env.get("W4VE_GAME_DIR") != str(root.resolve())
                or managed.env.get("W4VE_WHITELIST_PATH") != "auto"):
            raise AssertionError("installed runtime must supply the game directory for automatic whitelist resolution")
        credential = managed.env["W4VE_IDENTITY_TOKEN"]
        if "sdk/client" not in managed.env["PYTHONPATH"].replace("\\", "/"):
            raise AssertionError("runtime did not supply the SDK")
        ok, message = guardian.start_api()
        if not ok:
            raise AssertionError(message)
        try:
            managed_environment = dict(environment)
            managed_environment.update(managed.env)
            managed_environment["PYTHONPATH"] += os.pathsep + environment.get("PYTHONPATH", "")
            managed_code = (
                "import sys; sys.path.insert(0, " + repr(str(hub_parent)) + ");"
                "from hub import main; from fastapi.testclient import TestClient;"
                "client=TestClient(main.app); hello=client.get('/hello').json();"
                "assert hello['capabilities']['native_chat'];"
                "assert hello['endpoints']['chat']=='/v2/chat';"
                "assert client.get('/ready').status_code==200;"
                "assert client.get('/v2/chat/events').status_code==401;"
                "print('managed installed hub bootstrap passed')"
            )
            result = subprocess.run([sys.executable, "-c", managed_code], cwd=hub_parent,
                                    env=managed_environment, capture_output=True, text=True, timeout=25)
            if result.returncode:
                # Never echo a service credential even if an imported module logs it.
                raise AssertionError((result.stdout + result.stderr).replace(credential, "[redacted]"))
            if capture_tests is not None:
                check_maintenance(server, guardian, release, hub_parent)
        finally:
            guardian.stop_api()
        if core_tests is not None:
            environment["PYTHONPATH"] = str(hub_parent) + os.pathsep + environment.get("PYTHONPATH", "")
            result = subprocess.run([sys.executable, str(core_tests), "-v"], cwd=scratch,
                                    env=environment, capture_output=True, text=True, timeout=60)
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            if result.returncode:
                raise AssertionError("native core tests failed against installed package")
        if authority_tests is not None:
            environment["PYTHONPATH"] = os.pathsep.join([str(hub_parent), str(release),
                                                        str(release / "sdk/client"), environment.get("PYTHONPATH", "")])
            result = subprocess.run([sys.executable, str(authority_tests), "-v"], cwd=scratch,
                                    env=environment, capture_output=True, text=True, timeout=60)
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            if result.returncode:
                raise AssertionError("authority/native core integration failed against installed artifacts")
        if transport_tests is not None:
            result = subprocess.run([sys.executable, str(transport_tests), "-v"], cwd=scratch,
                                    env=environment, capture_output=True, text=True, timeout=60)
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            if result.returncode:
                raise AssertionError("transport tests failed against installed package")
        if filter_tests is not None:
            result = subprocess.run([sys.executable, str(filter_tests), "-v"], cwd=scratch,
                                    env=environment, capture_output=True, text=True, timeout=60)
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            if result.returncode:
                raise AssertionError("origin filter tests failed against installed package")
        if live_tests is not None:
            result = subprocess.run([sys.executable, str(live_tests), "-v"], cwd=scratch,
                                    env=environment, capture_output=True, text=True, timeout=60)
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            if result.returncode:
                raise AssertionError("live delivery tests failed against installed package")
        if context_tests is not None:
            result = subprocess.run([sys.executable, str(context_tests), "-v"], cwd=scratch,
                                    env=environment, capture_output=True, text=True, timeout=60)
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            if result.returncode:
                raise AssertionError("connection context tests failed against installed package")
        if capture_tests is not None:
            environment["PYTHONPATH"] = os.pathsep.join([str(hub_parent), str(release),
                                                        str(release / "sdk/client"), environment.get("PYTHONPATH", "")])
            origin_check = (
                "from pathlib import Path; import api, hub.game_capture;"
                "assert Path(api.__file__).resolve().is_relative_to(Path(" + repr(str(release)) + "));"
                "assert Path(hub.game_capture.__file__).resolve().is_relative_to(Path(" + repr(str(hub_parent)) + "))"
            )
            subprocess.run([sys.executable, "-c", origin_check], cwd=scratch, env=environment, check=True, timeout=15)
            result = subprocess.run([sys.executable, str(capture_tests), "-v"], cwd=scratch,
                                    env=environment, capture_output=True, text=True, timeout=180)
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            if result.returncode:
                raise AssertionError("capture consumer tests failed against installed artifacts")
        return {"runtime_version": version, "piece_version": record["version"],
                "installed_vouch": "passed", "installed_http_routes": "passed",
                "managed_identity_bootstrap": "passed",
                "native_core_tests": "passed" if core_tests is not None else "not tested",
                "authority_integration": "passed" if authority_tests is not None else "not tested",
                "transport_tests": "passed" if transport_tests is not None else "not tested",
                "filter_tests": "passed" if filter_tests is not None else "not tested",
                "live_delivery_tests": "passed" if live_tests is not None else "not tested",
                "connection_context_tests": "passed" if context_tests is not None else "not tested",
                "capture_consumer_tests": "passed" if capture_tests is not None else "not tested",
                "owned_service_maintenance": "passed" if capture_tests is not None else "not tested",
                "companion_install": "passed" if companion else "not included",
                "guardian_discord_minecraft": "not tested"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime_archive", type=Path)
    parser.add_argument("runtime_installer", type=Path)
    parser.add_argument("piece", type=Path)
    parser.add_argument("--core-tests", type=Path, help="trusted test file to run against installed hub")
    parser.add_argument("--authority-tests", type=Path, help="trusted integration test file")
    parser.add_argument("--transport-tests", type=Path, help="trusted delivery lease test file")
    parser.add_argument("--filter-tests", type=Path, help="trusted origin preference test file")
    parser.add_argument("--live-tests", type=Path, help="trusted live delivery and migration test file")
    parser.add_argument("--context-tests", type=Path, help="trusted reconnect context test file")
    parser.add_argument("--capture-tests", type=Path, help="trusted capture consumer and bootstrap test file")
    args = parser.parse_args()
    print(json.dumps(check(args.runtime_archive, args.runtime_installer, args.piece,
                           args.core_tests, args.authority_tests, args.transport_tests, args.filter_tests, args.live_tests, args.context_tests, args.capture_tests), sort_keys=True))

"""Run installed Fabric+hub with real TCP actors inside a disposable Docker QA.

Host driver for the already prepared MineWave QA folder only. Does not install
host software, pull images, publish ports, or mount production files.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import uuid

BASE = Path('/opt/w4ve-portability-qa-20261013')
ROOT = BASE / 'bridge-hub-live-20261016'


def run(label, respawn_discovery=False, provenance=False, relay=False, native_payload=False):
    if label not in ('game-hub-a', 'game-hub-b', 'game-hub-c', 'game-hub-d', 'game-hub-e', 'game-hub-f', 'game-hub-g', 'game-hub-h') or ROOT.resolve() != ROOT:
        raise ValueError('use an explicit isolated QA run label')
    work = ROOT / label
    if work.exists():
        raise ValueError('refusing to overwrite a previous QA run')
    inputs = ROOT / 'inputs'
    names = ('install.py', 'w4ve-0.3.0.tar.gz', 'wavechat-server.w4ve', 'game.zip',
             'fabric-api.jar', 'bridge.jar', 'check_bridge_game.py', 'bridge_game_actors.cjs')
    if relay:
        names += ('qa-tls.key', 'qa-tls.crt', 'qa-trust.p12')
    for name in names:
        if not (inputs / name).is_file() or (inputs / name).is_symlink():
            raise ValueError('missing ordinary QA input: ' + name)
    work.mkdir(mode=0o700)
    os.chown(work, 65534, 65534)
    manifest = {'inputs': {name: hashlib.sha256((inputs / name).read_bytes()).hexdigest() for name in names},
                'node_lock_sha256': hashlib.sha256((ROOT / 'node/package-lock.json').read_bytes()).hexdigest()}
    (work / 'inputs.json').write_text(json.dumps(manifest, sort_keys=True, indent=2))
    name = 'w4ve-hub-fabric-qa-' + uuid.uuid4().hex[:12]
    command = ['docker', 'run', '-d', '--name', name, '--network', 'none', '--user', '65534:65534',
               '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--read-only',
               '--tmpfs', '/tmp:rw,exec,nosuid,size=256m', '--memory', '2g', '--cpus', '2', '--pids-limit', '192',
               '--hostname', 'w4ve-qa', '--add-host', 'w4ve-qa:127.0.0.1',
               '--env', 'PYTHONPATH=/qa-deps', '--env', 'QA_HUB_ENABLED=true', '--env', 'QA_CHAT_ENABLED=true',
               '--workdir', '/qa']
    if respawn_discovery:
        command += ['--env', 'QA_REQUIRE_RESPAWN_DISCOVERY=true']
    if provenance:
        command += ['--env', 'QA_REQUIRE_PROVENANCE=true']
    if relay:
        command += ['--env', 'QA_REQUIRE_RELAY=true', '--env', 'NODE_EXTRA_CA_CERTS=/qa/inputs/qa-tls.crt']
    if native_payload:
        if not relay:
            raise ValueError('native payload fixture requires relay')
        command += ['--env', 'QA_REQUIRE_NATIVE_PAYLOAD=true']
    mounts = [(work, '/qa', False), (inputs, '/qa/inputs', True),
              (BASE / 'fabric-20261014/jre-21', '/qa/jre', True), (BASE / 'deps', '/qa-deps', True),
              (ROOT / 'node', '/qa/node', True),
              (ROOT / 'tools/node-dist/node-v22.23.3-linux-x64', '/qa-node', True)]
    for source, target, readonly in mounts:
        command += ['--mount', 'type=bind,source=%s,target=%s%s' % (source, target, ',readonly' if readonly else '')]
    command += ['python:3.11.14-slim', 'python', '/qa/inputs/check_bridge_game.py']
    subprocess.run(command, check=True, capture_output=True, timeout=30)
    try:
        deadline = time.monotonic() + 180
        while not (work / 'work/ready.signal').exists():
            state = subprocess.run(['docker', 'inspect', '--format', '{{.State.Running}}', name],
                                   check=True, capture_output=True, text=True, timeout=10)
            if state.stdout.strip() != 'true' or time.monotonic() > deadline:
                raise AssertionError('QA Fabric/hub did not become ready; inspect QA logs')
            time.sleep(1)
        with (work / 'actors.log').open('w') as log:
            subprocess.run(['docker', 'exec', '--user', '65534:65534', name,
                            '/qa-node/bin/node', '/qa/inputs/bridge_game_actors.cjs'],
                           stdout=log, stderr=log, check=True, timeout=100)
        result = subprocess.run(['docker', 'wait', name], check=True, capture_output=True, text=True, timeout=80)
        if result.stdout.strip() != '0':
            raise AssertionError('QA Fabric/hub driver did not exit cleanly')
        answer = json.loads((work / 'work/result.json').read_text())
        if answer.get('hub_canonical_capture') != 'passed':
            raise AssertionError('hub capture was not checked')
        return answer
    finally:
        output = subprocess.run(['docker', 'logs', name], capture_output=True, text=True, timeout=15)
        (work / 'driver.log').write_text(output.stdout + output.stderr)
        # Only the exact container successfully created above, never a user
        # supplied name or another service. Fixture files remain for inspection.
        subprocess.run(['docker', 'rm', '-f', name], check=True, capture_output=True, timeout=30)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', choices=('game-hub-a', 'game-hub-b', 'game-hub-c', 'game-hub-d', 'game-hub-e', 'game-hub-f', 'game-hub-g', 'game-hub-h'), required=True)
    parser.add_argument('--respawn-discovery', action='store_true')
    parser.add_argument('--provenance', action='store_true')
    parser.add_argument('--relay', action='store_true')
    parser.add_argument('--native-payload', action='store_true')
    args = parser.parse_args()
    print(json.dumps(run(args.run, args.respawn_discovery, args.provenance, args.relay, args.native_payload), sort_keys=True))

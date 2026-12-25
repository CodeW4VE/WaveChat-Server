"""Real Java HTTPS client -> installed WaveChat -> installed W4VE authority in QA."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request


def run_checked(command):
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    if result.returncode:
        # Fixture credentials and certificates are not useful console diagnostics.
        raise AssertionError("QA helper failed: " + Path(command[0]).name)


def check(args):
    spec = importlib.util.spec_from_file_location("qa_installer", args.installer)
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    with tempfile.TemporaryDirectory(prefix="wavechat-java-https-") as temp:
        work = Path(temp)
        version, _, _ = installer.read_archive(args.runtime)
        installer.install(args.runtime, work / "runtime", work / "bin")
        release = work / "runtime/releases" / version
        sys.path[:0] = [str(release), str(release / "sdk/client")]
        import w4ve
        import package
        import api
        root = work / "community"
        (root / "server").mkdir(parents=True)
        (root / "server/whitelist.json").write_text("[]")
        (root / "w4ve.toml").write_text('[server]\nkind="server"\nmc="1.21"\ngame_dir="server"\n')
        server = w4ve.Server(root)
        installation = package.Install(args.piece, server)
        actions, problems = installation.plan()
        if problems:
            raise AssertionError("package refused")
        installation.apply(actions)
        installation.commit()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        address = "https://localhost:%d" % port
        result = w4ve.main(["--dir", str(root), "configure", "wavechat-server", "--set", "native_chat=true",
                           "--set", "public_url=" + address, "--set", "uploads=false", "--set", "dms=false"])
        if result:
            raise AssertionError("pairing refused")
        key_store = work / "tls.p12"
        java_dir = args.java_home / "bin"
        run_checked([str(java_dir / "keytool.exe" if os.name == "nt" else java_dir / "keytool"), "-genkeypair",
                     "-alias", "qa", "-keyalg", "RSA", "-keysize", "2048", "-storetype", "PKCS12",
                     "-keystore", str(key_store), "-storepass", "fixture-only", "-keypass", "fixture-only",
                     "-dname", "CN=localhost", "-validity", "1", "-ext", "SAN=dns:localhost,ip:127.0.0.1"])
        pem = work / "tls.pem"
        run_checked([str(args.openssl), "pkcs12", "-in", str(key_store), "-passin", "pass:fixture-only",
                     "-nodes", "-out", str(pem)])
        classes = work / "classes"
        classes.mkdir()
        sources = [args.client_source / relative for relative in (
            "src/main/java/xyz/w4ve/wavemotes/server/IdentityProof.java",
            "src/main/java/xyz/w4ve/wavemotes/server/IdentityBinding.java",
            "src/main/java/xyz/w4ve/wavemotes/server/NativeHttp.java",
            "src/main/java/xyz/w4ve/wavemotes/server/NativeTransport.java",
            "src/main/java/xyz/w4ve/wavemotes/server/NativeMessage.java",
            "src/main/java/xyz/w4ve/wavemotes/server/NativeProvenance.java",
            "src/client/java/xyz/w4ve/wavemotes/client/hub/NativeConnection.java",
            "src/client/java/xyz/w4ve/wavemotes/client/chat/NativeTimeline.java",
            "tools/NativeConnectionCheck.java")]
        javac = java_dir / ("javac.exe" if os.name == "nt" else "javac")
        java = java_dir / ("java.exe" if os.name == "nt" else "java")
        run_checked([str(javac), "--release", "21", "-cp", str(args.gson), "-d", str(classes), *map(str, sources)])
        authority = api.Api(root, address="127.0.0.1:0", tokens_required=True)
        ok, message = authority.start()
        if not ok:
            raise AssertionError(message)
        service_token = authority.tokens.service_identity("wavechat-hub")
        environment = {k: v for k, v in os.environ.items() if not k.startswith("W4VE_")}
        environment.update(PYTHONPATH=os.pathsep.join([str(root / "w4ve/service/wavechat"), str(release / "sdk/client"),
                                                      environment.get("PYTHONPATH", "")]),
                           W4VE_NATIVE_CHAT="true", W4VE_PUBLIC_URL=address,
                           W4VE_SERVER_ROOT=str(root), W4VE_DATA_DIR=str(root / "data"), W4VE_UPLOADS="false", W4VE_DMS="false",
                           W4VE_PAIRING_CONFIG=str(root / "w4ve/service/wavechat/native.json"),
                           W4VE_IDENTITY_TOKEN=service_token,
                           W4VE_IDENTITY_ADDRESS="127.0.0.1:%d" % authority.httpd.server_address[1])
        log = (work / "hub.log").open("w")
        child = None
        try:
            child = subprocess.Popen([sys.executable, "-m", "uvicorn", "hub.main:app", "--host", "127.0.0.1",
                                      "--port", str(port), "--ssl-keyfile", str(pem), "--ssl-certfile", str(pem)],
                                     cwd=root, env=environment, stdout=log, stderr=log)
            context = ssl.create_default_context(cafile=str(pem))
            deadline = time.monotonic() + 15
            ready = False
            while time.monotonic() < deadline and child.poll() is None:
                try:
                    with urllib.request.urlopen(address + "/hello", context=context, timeout=1) as response:
                        ready = json.loads(response.read())["capabilities"]["native_chat"]
                        if ready:
                            break
                except OSError:
                    time.sleep(0.1)
            if not ready:
                raise AssertionError("installed TLS hub did not become ready")
            result = subprocess.run([str(java), "-Djavax.net.ssl.trustStore=" + str(key_store),
                                     "-Djavax.net.ssl.trustStorePassword=fixture-only", "-cp",
                                     str(classes) + os.pathsep + str(args.gson), "NativeConnectionCheck",
                                     str(root / "server/config/wavechat")], capture_output=True, text=True, timeout=30)
            if result.returncode:
                lines = [line for line in result.stderr.splitlines() if line.startswith("\tat ")]
                raise AssertionError("native Java HTTPS checks failed\n" + "\n".join(lines))
            return {"installed_runtime_and_piece": "passed", "java_https_session_and_messages": "passed",
                    "private_channel_and_account_scope": "passed", "minecraft_and_gl": "not tested"}
        finally:
            if child is not None:
                if child.poll() is None:
                    child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
            log.close()
            authority.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("runtime", "installer", "piece", "java-home", "openssl", "gson", "client-source"):
        parser.add_argument("--" + name, type=Path, required=True)
    print(json.dumps(check(parser.parse_args()), sort_keys=True))

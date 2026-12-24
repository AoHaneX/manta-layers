"""Starts mantalayers-mcp.exe from the extracted portable archive, as a client would, and checks it really works.

    python packaging/verify_mcp.py --zip dist/release/MantaLayers-vX.Y.Z-win64.zip

The archive is extracted into a folder with spaces and accents, the PATH holds only the Windows folders (no Python) and
the user profile is a temporary one. Standard library only.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--zip", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="manta-mcp-", ignore_cleanup_errors=True) as temporary:
        base = Path(temporary)
        target = base / "Dossier d'essai é" / "MantaLayers"
        with zipfile.ZipFile(args.zip) as archive:
            archive.extractall(target)
        exe = target / "mcp" / "mantalayers-mcp.exe"
        if not exe.is_file():
            print(f"missing {exe.relative_to(base)}", file=sys.stderr)
            return 1
        data = base / "données"
        data.mkdir()
        system = os.environ.get("SystemRoot", r"C:\Windows")
        env = {"PATH": os.pathsep.join([rf"{system}\System32", system]), "SYSTEMROOT": system,
               "LOCALAPPDATA": str(base / "Local"), "APPDATA": str(base / "Roaming"), "TEMP": str(base / "Temp"),
               "TMP": str(base / "Temp")}  # fmt: skip
        for folder in ("Local", "Roaming", "Temp"):
            (base / folder).mkdir()
        version = subprocess.run([str(exe), "--version"], capture_output=True, text=True, env=env, timeout=60)
        print(version.stdout.strip())
        if version.returncode:
            return 1
        process = subprocess.Popen([str(exe), "--allow-dir", str(data)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=env)  # fmt: skip
        counter = 0

        def request(method, params=None):
            nonlocal counter
            counter += 1
            line = json.dumps({"jsonrpc": "2.0", "id": counter, "method": method, "params": params or {}})
            process.stdin.write(line.encode() + b"\n")
            process.stdin.flush()
            while True:
                answer = process.stdout.readline()
                if not answer:
                    raise SystemExit("server stopped: " + process.stderr.read().decode(errors="replace"))
                message = json.loads(answer)  # anything but protocol on stdout would fail here
                if message.get("id") == counter:
                    return message["result"]

        try:
            request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "verify", "version": "0"}})  # fmt: skip
            process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            process.stdin.flush()
            tools = request("tools/list")["tools"]
            created = request("tools/call", {"name": "mantalayers_create_project", "arguments": {
                "output": str(data / "essai é.manta"), "width": 320, "height": 200, "background": "#336699",
                "confirm": True,
                "operations": [{"op": "add_text", "text": "Manta", "font_size": 40, "x": 20, "y": 20}]}})  # fmt: skip
            if created.get("isError"):
                print(created, file=sys.stderr)
                return 1
            preview = request("tools/call", {"name": "mantalayers_render_preview",
                                             "arguments": {"source": str(data / "essai é.manta")}})  # fmt: skip
            if not any(item["type"] == "image" for item in preview["content"]):
                print("no preview image", file=sys.stderr)
                return 1
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
        print(f"{len(tools)} tools, project created, preview returned.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""The real stdio MCP server, driven with raw JSON-RPC like any client would."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from app.assistant.tools import TOOLS

ROOT = Path(__file__).resolve().parent.parent


class Client:
    def __init__(self, *arguments):
        environment = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}
        exe = os.environ.get("MANTALAYERS_MCP_EXE")  # set it to run this whole file against the frozen executable
        command = [exe] if exe else [sys.executable, "-m", "app.assistant"]
        self.process = subprocess.Popen([*command, *arguments], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment, cwd=ROOT)
        self.identifier = 0
        self.stray = []

    def send(self, message):
        self.process.stdin.write((json.dumps(message) + "\n").encode())
        self.process.stdin.flush()

    def request(self, method, params=None):
        self.identifier += 1
        self.send({"jsonrpc": "2.0", "id": self.identifier, "method": method, "params": params or {}})
        while True:
            line = self.process.stdout.readline()
            assert line, self.process.stderr.read().decode(errors="replace")
            try:
                message = json.loads(line)
            except ValueError:
                self.stray.append(line)  # anything but protocol on stdout is a bug
                continue
            if message.get("id") == self.identifier:
                return message

    def start(self):
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "test", "version": "0"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    def call(self, name, **arguments):
        return self.request("tools/call", {"name": name, "arguments": arguments})["result"]

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.process.kill()


@pytest.fixture
def folder(tmp_path):
    (tmp_path / "in").mkdir()
    (tmp_path / "out").mkdir()
    Image.new("RGBA", (80, 80), (200, 30, 30, 255)).save(tmp_path / "in" / "a.png")
    return tmp_path


def test_listing_matches_the_catalogue_and_read_only_hides_writes(folder):
    client = Client("--allow-dir", str(folder)).start()
    try:
        names = {tool["name"] for tool in client.request("tools/list")["result"]["tools"]}
        assert names == {tool.name for tool in TOOLS}
    finally:
        client.close()
    client = Client("--allow-dir", str(folder), "--read-only").start()
    try:
        names = {tool["name"] for tool in client.request("tools/list")["result"]["tools"]}
        assert names == {tool.name for tool in TOOLS if tool.permission == "read"}
        refused = client.call("mantalayers_create_project", output=str(folder / "out" / "x.manta"), confirm=True)
        assert refused["isError"] is True and not (folder / "out" / "x.manta").exists()
    finally:
        client.close()


def test_full_flow_over_stdio_with_an_image_preview(folder):
    client = Client("--allow-dir", str(folder)).start()
    try:
        created = client.call("mantalayers_create_project", output=str(folder / "out" / "p.manta"), width=400,
                              height=300, confirm=True,
                              operations=[{"op": "add_image", "path": str(folder / "in" / "a.png"), "x": 10, "y": 10}])
        assert not created.get("isError"), created
        assert created["structuredContent"]["applied"] is True
        project = created["structuredContent"]["output"]["path"]

        preview = client.call("mantalayers_render_preview", source=project, max_side=200)
        kinds = [item["type"] for item in preview["content"]]
        assert "image" in kinds and "text" in kinds
        image = next(item for item in preview["content"] if item["type"] == "image")
        assert image["mimeType"] == "image/png" and len(image["data"]) > 100

        bad = client.call("mantalayers_inspect_project", source=str(folder / "out" / "absent.manta"))
        assert bad["isError"] is True
        assert json.loads(bad["content"][0]["text"])["error"]["code"] == "not_found"
        assert client.stray == []  # stdout only ever carried protocol messages
    finally:
        client.close()
    assert client.process.returncode == 0


def test_server_refuses_outside_paths_over_stdio(folder, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    Image.new("RGBA", (10, 10)).save(outside / "s.png")
    client = Client("--allow-dir", str(folder)).start()
    try:
        result = client.call("mantalayers_create_project", output=str(outside / "x.manta"), confirm=True)
        assert result["isError"] is True and not (outside / "x.manta").exists()
    finally:
        client.close()


def test_accents_and_spaces_in_paths(tmp_path):
    folder = tmp_path / "Dossier é à (test)"
    folder.mkdir()
    client = Client("--allow-dir", str(folder)).start()
    try:
        result = client.call("mantalayers_create_project", output=str(folder / "projet été.manta"), confirm=True)
        assert result["structuredContent"]["applied"] is True
    finally:
        client.close()
    assert (folder / "projet été.manta").exists()

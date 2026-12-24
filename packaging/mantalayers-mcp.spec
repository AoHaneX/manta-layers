# PyInstaller recipe of the MCP server and command line: its own folder with a console executable (stdio needs the
# standard streams; the client starts it hidden). build.ps1 builds it and copies it to <app>\mcp\ next to MantaLayers.exe.
# Run directly with: pyinstaller packaging/mantalayers-mcp.spec
import re
from pathlib import Path

from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

ROOT = Path(SPECPATH).parent
VERSION = re.search(r'__version__\s*=\s*"([^"]+)"', (ROOT / "app" / "__init__.py").read_text(encoding="utf-8")).group(1)
NUMBERS = tuple(int(part) for part in re.findall(r"\d+", VERSION)[:3]) + (0,) * 3

version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=NUMBERS[:4], prodvers=NUMBERS[:4]),
    kids=[
        StringFileInfo([StringTable("040C04B0", [
            StringStruct("CompanyName", "Blue Shrimp"),
            StringStruct("FileDescription", "Manta Layers MCP"),
            StringStruct("FileVersion", VERSION),
            StringStruct("InternalName", "mantalayers-mcp"),
            StringStruct("LegalCopyright", "Code MIT"),
            StringStruct("OriginalFilename", "mantalayers-mcp.exe"),
            StringStruct("ProductName", "Manta Layers MCP"),
            StringStruct("ProductVersion", VERSION),
        ])]),
        VarFileInfo([VarStruct("Translation", [0x040C, 1200])]),
    ],
)

# Rendering needs QtCore, QtGui and QtWidgets (QGraphicsScene) and the "windows" platform plugin: unlike "offscreen"
# it has a font database, so text is measured with real fonts. No window is ever shown.
a = Analysis(
    [str(ROOT / "packaging" / "mcp_launcher.py")],
    pathex=[str(ROOT)],
    # Only what the editor core needs; no assets, templates or examples (the server never opens the interface).
    datas=[],
    hiddenimports=["app.assistant.server"],
    excludes=[
        "numpy", "onnxruntime", "tkinter", "mcp.cli",
        "PySide6.QtNetwork", "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtPdf", "PySide6.QtSvg",
        "PySide6.QtOpenGL", "PySide6.QtOpenGLWidgets", "PySide6.QtDBus", "PySide6.QtConcurrent",
    ],
    noarchive=False,
)
# Not used without a window: software OpenGL (20 MB), image-format and style plug-ins (PNG is built into QtGui and
# Pillow reads the other formats), translations, and every platform plug-in but "windows".
UNUSED = (
    "opengl32sw.dll", "qtranslations", "qdirect2d", "qminimal", "qoffscreen", "qwebgl", "qstyle", "qtls", "qnetwork",
    "qt6network", "qt6svg", "imageformats", "_avif", "plugins/styles", "plugins/iconengines", "plugins/generic",
)
a.binaries = [entry for entry in a.binaries if not any(word in entry[0].lower().replace("\\", "/") for word in UNUSED)]
a.datas = [entry for entry in a.datas if "translations" not in entry[0].lower()]

pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="mantalayers-mcp",
    icon=str(ROOT / "assets" / "manta.ico"),
    version=version_info,
    console=True,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="mantalayers-mcp", upx=False)

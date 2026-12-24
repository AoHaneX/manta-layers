"""Qt set-up without a window, and rendering through the editor's own engine.

The Windows platform plugin is used on Windows because Qt's ``offscreen`` one has no font database
there (text would be measured and drawn with a placeholder); no window is ever created or shown.
Elsewhere (CI) ``offscreen`` is used. ``QT_QPA_PLATFORM`` set by the caller is respected, except in the frozen
executable, which ships the Windows plugin only: a missing plugin would raise a modal dialog that nobody can answer
in a stdio server.
"""
from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

from PIL import Image

from app import export
from app.model import Document
from app.paths import user_data_directory
from app.timeline import document_duration, export_segments

from .access import claim, temporary_name
from .errors import ToolError, invalid
from .limits import (
    MAX_ANIMATION_EXPORT_BYTES,
    MAX_EXPORT_FRAMES,
    MAX_EXPORT_PIXELS,
    MAX_INLINE_IMAGE_BYTES,
    MAX_PREVIEW_SIDE,
    MAX_REGION_PIXELS,
)

_app = None


def gfx():
    """The editor's ``app.graphics`` module, after the Qt application exists."""
    global _app
    if _app is None:
        if getattr(sys, "frozen", False) and sys.platform == "win32":
            os.environ["QT_QPA_PLATFORM"] = "windows"
        else:
            os.environ.setdefault("QT_QPA_PLATFORM", "windows" if sys.platform == "win32" else "offscreen")
        from PySide6.QtWidgets import QApplication
        _app = QApplication.instance() or QApplication(["mantalayers-mcp"])
        _load_user_fonts()
    from app import graphics
    return graphics


def _load_user_fonts() -> None:
    """The fonts the editor imported by the user (read only): text then looks as it does in the editor."""
    from PySide6.QtGui import QFontDatabase
    folder = user_data_directory() / "fonts"
    try:
        paths = sorted(folder.iterdir()) if folder.is_dir() else []
    except OSError:
        paths = []
    for path in paths:
        if path.is_file() and path.suffix.lower() in (".ttf", ".otf", ".ttc"):
            QFontDatabase.addApplicationFont(str(path))
    from app import graphics
    graphics.forget_font_families()


def platform_name() -> str:
    gfx()
    from PySide6.QtGui import QGuiApplication
    return QGuiApplication.platformName()


# --- Rendering ----------------------------------------------------------------------------


def check_canvas(document: Document) -> None:
    if document.width * document.height > MAX_EXPORT_PIXELS:
        raise ToolError("limit_exceeded",
                        f"Canevas trop grand pour un rendu ({document.width} × {document.height} px) : "
                        f"{MAX_EXPORT_PIXELS // 1_000_000} millions de pixels au plus.")


def _fit_size(document: Document, max_side: int) -> tuple[int, int]:
    scale = min(1.0, max_side / max(document.width, document.height))
    return max(1, round(document.width * scale)), max(1, round(document.height * scale))


def render_full(document: Document, time_ms: float = 0) -> Image.Image:
    """The document at its exact size, with its background (transparent when it has none)."""
    check_canvas(document)
    g = gfx()
    return g.qimage_to_pil(g.render_document(document, time_ms=time_ms))


def render_reduced(document: Document, max_side: int, time_ms: float = 0) -> Image.Image:
    """The document drawn directly at the reduced size: no full-size image is made."""
    from PySide6.QtCore import QSize
    g = gfx()
    width, height = _fit_size(document, min(max_side, MAX_PREVIEW_SIDE))
    return g.qimage_to_pil(g.render_document(document, fit=QSize(width, height), time_ms=time_ms))


def render_box(document: Document, box, max_side: int, time_ms: float = 0) -> Image.Image:
    """A rectangle of the canvas (``geometry.Box``, document pixels), shown at most ``max_side`` px wide."""
    from PySide6.QtCore import QRectF, QSize
    left, top = max(0.0, box.x), max(0.0, box.y)
    right, bottom = min(float(document.width), box.right), min(float(document.height), box.bottom)
    if right - left < 1 or bottom - top < 1:
        raise invalid("La zone demandée est hors du canevas ou plus petite qu'un pixel.")
    width, height = right - left, bottom - top
    scale = min(1.0, min(max_side, MAX_PREVIEW_SIDE) / max(width, height))
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    if size[0] * size[1] > MAX_REGION_PIXELS:
        raise ToolError("limit_exceeded", "La zone rendue serait trop grande.")
    g = gfx()
    return g.qimage_to_pil(g.render_region(document, QRectF(left, top, width, height), QSize(*size), time_ms))


def render_layer(document: Document, layer_id: str, crop: bool) -> tuple[Image.Image, tuple[int, int] | None]:
    """One layer alone, shown even when hidden, with its transformations; its pixels outside the canvas are kept.

    With ``crop`` the image holds only the layer's visible pixels and the document position of its top-left
    corner is returned; otherwise it is canvas-sized. Raises ``not_found``-like ``invalid`` when nothing shows.
    """
    g = gfx()
    layer = document.layer(layer_id)
    if layer is None:
        raise ToolError("not_found", f"Calque introuvable : {layer_id}")
    alone = layer.clone()
    alone.visible, alone.folder = True, None
    partial = Document(document.width, document.height, None, [alone], document.assets)
    if crop:
        found = g.render_layers_region(partial, [alone.id])
        if found is None:
            raise invalid("Ce calque n'affiche aucun pixel visible (transparent, ou entièrement effacé).")
        image, origin = found
        return image, origin
    return g.render_layers(partial, [alone.id], with_background=False), None


def checkerboard(size: tuple[int, int], tile: int = 16) -> Image.Image:
    """Light checkerboard shown behind transparent pixels, so that transparency is visible to the viewer."""
    pattern = Image.new("RGBA", (tile * 2, tile * 2), (255, 255, 255, 255))
    dark = Image.new("RGBA", (tile, tile), (204, 204, 204, 255))
    pattern.paste(dark, (0, 0))
    pattern.paste(dark, (tile, tile))
    board = Image.new("RGBA", size)
    for top in range(0, size[1], tile * 2):
        for left in range(0, size[0], tile * 2):
            board.paste(pattern, (left, top))
    return board


def with_matte(image: Image.Image, matte: str) -> Image.Image:
    """``image`` over a checkerboard, white or black when it has transparency; unchanged for ``none``."""
    image = image.convert("RGBA")
    if matte == "none" or image.getchannel("A").getextrema()[0] == 255:
        return image
    base = checkerboard(image.size) if matte == "checker" else Image.new(
        "RGBA", image.size, (255, 255, 255, 255) if matte == "white" else (0, 0, 0, 255))
    return Image.alpha_composite(base, image)


def inline_png(image: Image.Image, matte: str = "checker") -> tuple[bytes, tuple[int, int]]:
    """PNG bytes for an assistant, shrunk until they fit the inline limit; ``matte`` fills transparency."""
    from io import BytesIO
    image = with_matte(image, matte)
    for _attempt in range(8):
        output = BytesIO()
        image.save(output, format="PNG", optimize=True)
        if output.tell() <= MAX_INLINE_IMAGE_BYTES:
            return output.getvalue(), image.size
        image = image.resize((max(1, image.width * 3 // 4), max(1, image.height * 3 // 4)), Image.Resampling.LANCZOS)
    raise ToolError("limit_exceeded", "L'aperçu est trop lourd pour être renvoyé ; réduisez max_side.")


# --- Writing files ------------------------------------------------------------------------


def file_info(path: Path) -> dict:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": digest.hexdigest()}


def write_still(image: Image.Image, target: Path) -> dict:
    """Encode ``image`` (format from the suffix of ``target``) and give it its final name atomically."""
    temporary = temporary_name(target.parent, target.suffix)
    try:
        export.save_image(image, temporary)
        claim(temporary, target)
    except ValueError as exc:
        raise invalid(str(exc)) from exc
    finally:
        temporary.unlink(missing_ok=True)
    return {**file_info(target), "width": image.width, "height": image.height}


def write_animation(document: Document, target: Path, animation: str) -> dict:
    """Export the whole animation of ``document`` as a GIF or an APNG, as the editor does (one frame per change)."""
    document = document.clone()
    check_canvas(document)
    if document_duration(document) <= 0:
        raise invalid("Le document ne contient aucun calque animé : exportez-le comme image fixe.")
    segments = export_segments(document, quantum=10 if animation == "GIF" else 1)
    if len(segments) > MAX_EXPORT_FRAMES:
        raise ToolError("limit_exceeded", f"L'animation compterait {len(segments)} images : "
                        f"{MAX_EXPORT_FRAMES} au plus.")
    if len(segments) * document.width * document.height * 4 > MAX_ANIMATION_EXPORT_BYTES:
        raise ToolError("limit_exceeded", "L'animation serait trop volumineuse : réduisez le canevas ou sa durée.")
    from PIL import ImageChops
    g = gfx()
    renderer = g.DocumentRenderer(document)
    frames: list[Image.Image] = []
    durations: list[int] = []
    for instant, length in segments:
        image = g.qimage_to_pil(renderer.render(instant))
        if frames and ImageChops.difference(image, frames[-1]).getbbox(alpha_only=False) is None:
            durations[-1] += length  # nothing changed: the previous frame stays longer
        else:
            frames.append(image)
            durations.append(length)
    temporary = temporary_name(target.parent, target.suffix)
    try:
        export.save_animation(frames, durations, temporary, animation)
        claim(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return {**file_info(target), "width": document.width, "height": document.height,
            "frames": len(frames), "duration_ms": sum(durations)}


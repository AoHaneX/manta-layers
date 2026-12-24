"""Visual geometry of layers, measured with the editor's own transforms and items.

Coordinate system (also in docs/MCP.md): document pixels, origin at the top-left corner of the canvas,
x grows to the right, y grows downwards. A layer's ``x, y`` is the top-left corner of its unrotated box
and the pivot of its rotation; a positive rotation turns clockwise. Scales apply along the layer's own
axes before the rotation. "Visual bounds" are the axis-aligned box that contains the transformed layer.
"""
from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO

from PIL import Image

from app.model import ASSET_FORMATS, Document, Layer

from .errors import ToolError
from .render import gfx

ANCHORS = {
    "top_left": (0.0, 0.0), "top": (0.5, 0.0), "top_right": (1.0, 0.0),
    "left": (0.0, 0.5), "center": (0.5, 0.5), "right": (1.0, 0.5),
    "bottom_left": (0.0, 1.0), "bottom": (0.5, 1.0), "bottom_right": (1.0, 1.0),
}
MIN_SCALE, MAX_SCALE = 0.05, 50.0  # what Layer.from_dict keeps when a project is opened


@dataclass(frozen=True)
class Box:
    x: float
    y: float
    w: float
    h: float

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    def point(self, anchor: str) -> tuple[float, float]:
        fx, fy = ANCHORS[anchor]
        return self.x + self.w * fx, self.y + self.h * fy

    def union(self, other: Box) -> Box:
        left, top = min(self.x, other.x), min(self.y, other.y)
        return Box(left, top, max(self.right, other.right) - left, max(self.bottom, other.bottom) - top)

    def intersection(self, other: Box) -> Box | None:
        left, top = max(self.x, other.x), max(self.y, other.y)
        right, bottom = min(self.right, other.right), min(self.bottom, other.bottom)
        return Box(left, top, right - left, bottom - top) if right > left and bottom > top else None

    def padded(self, padding: float) -> Box:
        return Box(self.x - padding, self.y - padding, self.w + 2 * padding, self.h + 2 * padding)

    def to_dict(self) -> dict:
        return {"x": _r(self.x), "y": _r(self.y), "width": _r(self.w), "height": _r(self.h),
                "right": _r(self.right), "bottom": _r(self.bottom)}


def _r(value: float) -> float:
    return round(value + 0.0, 2)  # + 0.0 turns -0.0 into 0.0


def union_all(boxes: list[Box]) -> Box:
    result = boxes[0]
    for box in boxes[1:]:
        result = result.union(box)
    return result


class Measurer:
    """Measures the layers of one document; source image sizes are read once from the PNG headers."""

    def __init__(self, document: Document):
        self.document = document
        self._sizes: dict[str, tuple[int, int]] = {}

    def image_size(self, layer: Layer) -> tuple[int, int]:
        asset = layer.image_asset()
        if asset not in self._sizes:
            try:
                with Image.open(BytesIO(self.document.assets[asset]), formats=ASSET_FORMATS) as source:
                    self._sizes[asset] = source.size
            except Exception as exc:
                raise ToolError("invalid_project", f"Image illisible pour le calque « {layer.name} ».") from exc
        return self._sizes[asset]

    def local_rect(self, layer: Layer):
        """Bounding rectangle of the layer before scale and rotation (QRectF)."""
        from PySide6.QtCore import QRectF
        if layer.kind == "image":
            width, height = self.image_size(layer)
            return QRectF(0, 0, width, height)
        item = gfx().create_graphic(layer, self.document)
        return item.boundingRect()

    def nominal_size(self, layer: Layer) -> tuple[float, float]:
        """Size of the unrotated layer as displayed: image pixels, shape box or text frame, times the scales."""
        if layer.kind == "shape":
            return layer.shape_width * layer.sx, layer.shape_height * layer.sy
        rect = self.local_rect(layer)
        return rect.width() * layer.sx, rect.height() * layer.sy

    def bounds(self, layer: Layer) -> Box:
        """Visual bounds in the document: what the layer really covers once scaled, rotated and moved."""
        rect = gfx().layer_transform(layer).mapRect(self.local_rect(layer))
        return Box(rect.left(), rect.top(), rect.width(), rect.height())

    def group_bounds(self, layers: list[Layer]) -> Box:
        return union_all([self.bounds(layer) for layer in layers])


def font_report(layer: Layer) -> dict | None:
    """Substitution applied to a text layer whose font is not installed, else None."""
    if layer.kind != "text":
        return None
    g = gfx()
    if g.font_is_installed(layer.font_family):
        return None
    return {"requested": layer.font_family, "used": g.resolve_font_family(layer.font_family)}

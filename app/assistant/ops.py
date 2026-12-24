"""Typed editing operations on a Document, applied in order to an independent copy.

Each operation validates its own parameters (unknown properties are refused) and changes the document only
through the editor's model (``Document`` methods, ``Layer`` fields), never by editing the manifest. Layers of
one batch reference each other with temporary names: an operation that creates something takes ``ref``, later
operations write ``"@ref"`` where an id is expected. Identifiers of new layers are derived from the source
fingerprint and the ``ref``, so a plan and its application create the same ids.

Conventions (see app.assistant.geometry): document pixels, origin top-left, y downwards, rotation clockwise
around the layer's top-left pivot. ``x``/``y`` of the "add" operations place the *visual* anchor point of the
layer (default anchor ``top_left``); without ``x``/``y`` the layer is centred on the canvas.
"""
from __future__ import annotations

import hashlib
import logging
import re
from io import BytesIO
from typing import Annotated, Literal, Union

from PIL import Image, ImageChops
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

from app import selection
from app.imaging import alpha_bounds
from app.model import IMPORT_FORMATS, MAX_DIMENSION, MAX_DOCUMENT_PIXELS, MAX_LAYERS, Document, Layer, new_id

from .access import IMAGE_SUFFIXES, Access
from .errors import ToolError, invalid
from .geometry import ANCHORS, MAX_SCALE, MIN_SCALE, Box, Measurer, font_report
from .limits import (
    MAX_BATCH_IMAGES,
    MAX_COMPOSED_FRAMES,
    MAX_IMAGE_FILE_BYTES,
    MAX_NAME_CHARS,
    MAX_NEW_LAYERS,
    MAX_OPERATIONS,
    MAX_TEXT_CHARS,
)
from .render import gfx

LOG = logging.getLogger("mantalayers.mcp")

Hex = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]
Coord = Annotated[float, Field(allow_inf_nan=False, ge=-100_000, le=100_000)]
Length = Annotated[float, Field(allow_inf_nan=False, gt=0, le=MAX_DIMENSION * 2)]
Gap = Annotated[float, Field(allow_inf_nan=False, ge=-MAX_DIMENSION, le=MAX_DIMENSION)]
Opacity = Annotated[float, Field(allow_inf_nan=False, ge=0, le=1)]
Angle = Annotated[float, Field(allow_inf_nan=False, ge=-3600, le=3600)]
Ref = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
LayerId = Annotated[str, StringConstraints(min_length=1, max_length=80)]
Name = Annotated[str, StringConstraints(min_length=1, max_length=MAX_NAME_CHARS)]
Anchor = Literal["top_left", "top", "top_right", "left", "center", "right", "bottom_left", "bottom", "bottom_right"]
Layers = Annotated[list[LayerId], Field(min_length=1, max_length=MAX_NEW_LAYERS)]
Path_ = Annotated[str, StringConstraints(min_length=1, max_length=1024)]
FONT_SIZE = Annotated[int, Field(ge=8, le=300)]


class OpContext:
    """State of one batch: the working copy, the temporary names and what each operation touched."""

    def __init__(self, document: Document, access: Access, seed: str):
        self.doc = document
        self.access = access
        self.seed = seed
        self.measurer = Measurer(document)
        self.refs: dict[str, str] = {}
        self.index = 0
        self.created: list[str] = []
        self.modified: list[str] = []
        self.deleted: list[str] = []
        self.warnings: list[str] = []
        self.new_layers = 0
        self.images = 0

    # -- identifiers -----------------------------------------------------------------------

    def new_id(self, ref: str | None) -> str:
        """Deterministic id for something created by the current operation, remembered under ``ref``."""
        if ref is not None:
            if ref in self.refs:
                raise invalid(f"La référence « {ref} » est déjà utilisée dans ce lot.")
        identifier = hashlib.sha256(f"{self.seed}|{self.index}|{ref or ''}".encode()).hexdigest()[:32]
        if ref is not None:
            self.refs[ref] = identifier
        return identifier

    def _resolve(self, value: str) -> str:
        if value.startswith("@"):
            found = self.refs.get(value[1:])
            if found is None:
                raise invalid(f"Référence inconnue : {value}. Déclarez-la avec « ref » dans une opération précédente.")
            return found
        return value

    def layer(self, value: str) -> Layer:
        layer = self.doc.layer(self._resolve(value))
        if layer is None:
            raise ToolError("not_found", f"Calque introuvable : {value}. Les noms ne sont pas des identifiants : "
                            "utilisez mantalayers_list_layers.")
        return layer

    def layers(self, values: list[str]) -> list[Layer]:
        found = [self.layer(value) for value in values]
        if len({layer.id for layer in found}) != len(found):
            raise invalid("Un même calque est cité plusieurs fois.")
        return found

    def editable(self, layer: Layer) -> Layer:
        if layer.locked:
            raise ToolError("locked", f"Le calque « {layer.name} » ({layer.id}) est verrouillé : "
                            "déverrouillez-le d'abord avec update_layer (locked=false).")
        self.touch(layer)
        return layer

    def folder_id(self, value: str) -> str:
        identifier = self._resolve(value)
        if self.doc.folder(identifier) is None:
            raise ToolError("not_found", f"Dossier introuvable : {value}")
        return identifier

    def touch(self, layer: Layer) -> None:
        if layer.id not in self.modified and layer.id not in self.created:
            self.modified.append(layer.id)

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    # -- inputs ----------------------------------------------------------------------------

    def read_image(self, path: str) -> tuple[bytes, str]:
        if self.images >= MAX_BATCH_IMAGES:
            raise ToolError("limit_exceeded", f"{MAX_BATCH_IMAGES} images au plus par lot.")
        real = self.access.read_file(path, IMAGE_SUFFIXES, "image")
        if real.stat().st_size > MAX_IMAGE_FILE_BYTES:
            raise ToolError("limit_exceeded", f"Image trop volumineuse (plus de {MAX_IMAGE_FILE_BYTES >> 20} Mo) : {path}")
        self.images += 1
        return real.read_bytes(), real.stem

    def bounds(self, layer: Layer) -> Box:
        return self.measurer.bounds(layer)


# --- Shared helpers -------------------------------------------------------------------------


def check_scale(layer: Layer, sx: float, sy: float) -> None:
    if not (MIN_SCALE <= sx <= MAX_SCALE and MIN_SCALE <= sy <= MAX_SCALE):
        raise invalid(f"Taille hors limites pour « {layer.name} » : échelle X {sx:.3f}, Y {sy:.3f} "
                      f"(permis : {MIN_SCALE} à {MAX_SCALE}).")


def translate(layer: Layer, dx: float, dy: float) -> None:
    layer.x += dx
    layer.y += dy


def place_anchor(ctx: OpContext, layer: Layer, x: float | None, y: float | None, anchor: str) -> None:
    """Move ``layer`` so that the ``anchor`` point of its visual bounds lands on (x, y).

    An axis without a coordinate is centred on the canvas.
    """
    box = ctx.bounds(layer)
    px, py = box.point(anchor)
    dx = (x - px) if x is not None else (ctx.doc.width / 2 - box.cx)
    dy = (y - py) if y is not None else (ctx.doc.height / 2 - box.cy)
    translate(layer, dx, dy)


def keep_anchor(ctx: OpContext, layer: Layer, anchor: str, change) -> None:
    """Run ``change()``, then move the layer back so that the visual ``anchor`` point has not moved."""
    before = ctx.bounds(layer).point(anchor)
    change()
    after = ctx.bounds(layer).point(anchor)
    translate(layer, before[0] - after[0], before[1] - after[1])


def set_size(ctx: OpContext, layer: Layer, width: float | None, height: float | None) -> None:
    """Resize the unrotated displayed box. With one dimension, a layer with locked proportions keeps its ratio."""
    nominal_w, nominal_h = ctx.measurer.nominal_size(layer)
    base_w, base_h = nominal_w / layer.sx, nominal_h / layer.sy
    sx = width / base_w if width is not None else None
    sy = height / base_h if height is not None else None
    ratio = layer.sy / layer.sx
    if sx is None:
        sx = sy / ratio if layer.lock_ratio else layer.sx
    if sy is None:
        sy = sx * ratio if layer.lock_ratio else layer.sy
    check_scale(layer, sx, sy)
    layer.sx, layer.sy = sx, sy


def stack(ctx: OpContext, layer: Layer, above: str | None, below: str | None, folder: str | None) -> None:
    """Position of a new layer in the stack (default: top of the stack, outside folders)."""
    doc = ctx.doc
    if above or below:
        anchor = ctx.layer((above or below) or "")
        target = ctx.folder_id(folder) if folder else anchor.folder
        doc.move_layer(layer.id, anchor.id, bool(above), target)
    elif folder:
        doc.move_layer(layer.id, None, True, ctx.folder_id(folder))


def hex_up(value: str | None) -> str | None:
    return value.upper() if value else None


def _warn_font(ctx: OpContext, layer: Layer) -> None:
    report = font_report(layer)
    if report:
        ctx.warn(f"Police « {report['requested']} » absente : remplacée par « {report['used']} » "
                 "(elle n'est pas installée automatiquement).")


def _register(ctx: OpContext, layer: Layer, ref: str | None) -> None:
    layer.id = ctx.new_id(ref)
    ctx.created.append(layer.id)
    ctx.new_layers += 1
    if ctx.new_layers > MAX_NEW_LAYERS or len(ctx.doc.layers) > MAX_LAYERS:
        raise ToolError("limit_exceeded", f"Trop de calques : {MAX_NEW_LAYERS} ajoutés au plus par lot, "
                        f"{MAX_LAYERS} par projet.")


class Op(BaseModel):
    model_config = ConfigDict(extra="forbid")

    def run(self, ctx: OpContext) -> str:  # pragma: no cover - abstract
        raise NotImplementedError


class _Added(Op):
    """Creating operation: ``ref`` names the new layer for later operations ("@ref"); placement is visual."""

    ref: Ref | None = None
    name: Name | None = None
    x: Coord | None = None
    y: Coord | None = None
    anchor: Anchor = "top_left"
    above: LayerId | None = None
    below: LayerId | None = None
    folder: LayerId | None = None

    @model_validator(mode="after")
    def _one_side(self):
        if self.above and self.below:
            raise ValueError("above et below s'excluent")
        return self

    def _finish(self, ctx: OpContext, layer: Layer) -> None:
        _register(ctx, layer, self.ref)
        if self.name:
            layer.name = self.name
        place_anchor(ctx, layer, self.x, self.y, self.anchor)
        stack(ctx, layer, self.above, self.below, self.folder)


# --- Adding content -------------------------------------------------------------------------


class AddImage(_Added):
    """Import a PNG/JPEG/WebP/BMP, or a GIF/APNG (animated layer) from an allowed folder."""

    op: Literal["add_image"]
    path: Path_
    width: Length | None = None
    height: Length | None = None
    rotation: Angle = 0
    opacity: Opacity = 1
    visible: bool = True

    def run(self, ctx):
        contents, stem = ctx.read_image(self.path)
        try:
            layer = ctx.doc.add_image_bytes(contents, self.name or stem, center=False)
        except ValueError as exc:
            raise invalid(str(exc)) from exc
        if self.width is not None or self.height is not None:
            set_size(ctx, layer, self.width, self.height)
        layer.rotation, layer.opacity, layer.visible = self.rotation, self.opacity, self.visible
        self._finish(ctx, layer)
        return f"Image « {layer.name} » ajoutée" + (" (animée)" if layer.is_animated else "")


class AddAnimation(_Added):
    """Compose an animated layer from 2 to 120 same-size images shown for the given durations (loops forever)."""

    op: Literal["add_animation"]
    paths: Annotated[list[Path_], Field(min_length=2, max_length=MAX_COMPOSED_FRAMES)]
    durations_ms: Annotated[list[Annotated[int, Field(ge=20, le=60_000)]], Field(min_length=1)]
    width: Length | None = None
    height: Length | None = None

    def run(self, ctx):
        if len(self.durations_ms) not in (1, len(self.paths)):
            raise invalid("durations_ms : une durée pour toutes les images, ou une durée par image.")
        durations = self.durations_ms * len(self.paths) if len(self.durations_ms) == 1 else self.durations_ms
        from app.animation import encode_apng
        frames = []
        for path in self.paths:
            contents, _stem = ctx.read_image(path)
            try:
                with Image.open(BytesIO(contents), formats=IMPORT_FORMATS) as source:
                    source.load()
                    frames.append(source.convert("RGBA"))
            except Exception as exc:
                raise invalid(f"Image illisible : {path}") from exc
        if len({frame.size for frame in frames}) != 1:
            raise invalid("Toutes les images d'une animation doivent avoir la même taille.")
        try:
            layer = ctx.doc.add_image_bytes(encode_apng(frames, durations), self.name or "Animation", center=False)
        except ValueError as exc:
            raise invalid(str(exc)) from exc
        if self.width is not None or self.height is not None:
            set_size(ctx, layer, self.width, self.height)
        self._finish(ctx, layer)
        return f"Animation « {layer.name} » composée ({len(frames)} images, {sum(durations)} ms)"


class _TextStyle(BaseModel):
    font_family: Name | None = None
    font_size: FONT_SIZE | None = None
    color: Hex | None = None
    background: Hex | None = Field(None, description="Background colour of the text box (no transparency).")
    character_spacing: Annotated[float, Field(ge=-50, le=200, allow_inf_nan=False)] | None = None
    deformation: Literal["straight", "arc", "u", "u_inverted", "custom"] | None = None
    curve_intensity: Annotated[float, Field(ge=-100, le=100, allow_inf_nan=False)] | None = None
    path_alignment: Literal["left", "center", "right"] | None = None
    path_orientation: Literal["tangent", "horizontal"] | None = None


def _style_text(layer: Layer, style: _TextStyle) -> None:
    if style.font_family is not None:
        layer.font_family = style.font_family
    if style.font_size is not None:
        layer.font_size = style.font_size
    if style.color is not None:
        layer.color = style.color.upper()
    if style.background is not None:
        layer.text_background = style.background.upper()
    if style.character_spacing is not None:
        layer.character_spacing = style.character_spacing
    if style.deformation is not None:
        layer.text_deformation = style.deformation
        if style.curve_intensity is None and style.deformation in ("arc", "u", "u_inverted"):
            layer.curve_intensity = 50.0
    if style.curve_intensity is not None:
        layer.curve_intensity = style.curve_intensity
    if style.path_alignment is not None:
        layer.path_alignment = style.path_alignment
    if style.path_orientation is not None:
        layer.path_orientation = style.path_orientation


class _TextOp(_Added, _TextStyle):
    rotation: Angle = 0
    opacity: Opacity = 1

    def _make(self, ctx: OpContext, text: str) -> Layer:
        layer = ctx.doc.add_text(text)
        _style_text(layer, self)
        layer.rotation, layer.opacity = self.rotation, self.opacity
        _warn_font(ctx, layer)
        return layer


Text = Annotated[str, StringConstraints(min_length=1, max_length=MAX_TEXT_CHARS)]


class AddText(_TextOp):
    """Add an editable text layer (never flattened). Newlines make several lines; text has no automatic wrapping."""

    op: Literal["add_text"]
    text: Text

    def run(self, ctx):
        layer = self._make(ctx, self.text)
        self._finish(ctx, layer)
        return f"Texte « {self.text.splitlines()[0][:40]} » ajouté"

class AddTitle(_TextOp):
    """A text layer centred horizontally (or aligned) at ``margin`` px from the top edge of the canvas."""

    op: Literal["add_title"]
    text: Text
    margin: Annotated[float, Field(ge=0, le=MAX_DIMENSION)] = 40
    align: Literal["left", "center", "right"] = "center"
    font_size: FONT_SIZE | None = 72

    def run(self, ctx):
        layer = self._make(ctx, self.text)
        _register(ctx, layer, self.ref)
        if self.name:
            layer.name = self.name
        box = ctx.bounds(layer)
        target_x = {"left": self.margin, "center": (ctx.doc.width - box.w) / 2,
                    "right": ctx.doc.width - self.margin - box.w}[self.align]
        translate(layer, target_x - box.x, self.margin - box.y)
        stack(ctx, layer, self.above, self.below, self.folder)
        return f"Titre « {self.text.splitlines()[0][:40]} » ajouté"


class AddCaption(_TextOp):
    """A text layer placed under (or above) another layer, centred on it."""

    op: Literal["add_caption"]
    text: Text
    target: LayerId
    gap: Gap = 12
    side: Literal["below", "above"] = "below"
    font_size: FONT_SIZE | None = 28

    def run(self, ctx):
        target = ctx.layer(self.target)
        layer = self._make(ctx, self.text)
        _register(ctx, layer, self.ref)
        if self.name:
            layer.name = self.name
        reference, box = ctx.bounds(target), ctx.bounds(layer)
        top = reference.bottom + self.gap if self.side == "below" else reference.y - self.gap - box.h
        translate(layer, reference.cx - box.cx, top - box.y)
        stack(ctx, layer, self.above, self.below, self.folder)
        return f"Légende « {self.text.splitlines()[0][:40]} » ajoutée sous « {target.name} »"


class AddBullets(_TextOp):
    """A bullet list as one text layer: ``items`` become lines prefixed with ``bullet``."""

    op: Literal["add_bullets"]
    items: Annotated[list[Annotated[str, StringConstraints(min_length=1, max_length=500)]],
                     Field(min_length=1, max_length=100)]
    bullet: Annotated[str, StringConstraints(min_length=1, max_length=4)] = "•"

    def run(self, ctx):
        layer = self._make(ctx, "\n".join(f"{self.bullet} {item}" for item in self.items))
        self._finish(ctx, layer)
        return f"Liste de {len(self.items)} puces ajoutée"


class AddShape(_Added):
    """Add a vector shape (never flattened). A box of ``width`` × ``height``; shapes need a fill or a stroke."""

    op: Literal["add_shape"]
    shape: Literal["rectangle", "ellipse", "polygon", "line", "arrow", "speech", "thought", "banner"] = "rectangle"
    width: Length = 200
    height: Length = 120
    fill: Hex | None = None
    stroke: Hex | None = None
    stroke_width: Annotated[float, Field(ge=0, le=500, allow_inf_nan=False)] = 0
    corner_radius: Annotated[float, Field(ge=0, le=MAX_DIMENSION, allow_inf_nan=False)] = 0
    sides: Annotated[int, Field(ge=3, le=24)] = 6
    rotation: Angle = 0
    opacity: Opacity = 1

    def run(self, ctx):
        from app.shape_item import SHAPE_TYPE_LABELS
        layer = Layer(name=SHAPE_TYPE_LABELS[self.shape].split(" /")[0], kind="shape", shape_type=self.shape,
                      shape_width=self.width, shape_height=self.height, fill_color=hex_up(self.fill),
                      stroke_color=hex_up(self.stroke), stroke_width=self.stroke_width,
                      corner_radius=self.corner_radius, polygon_sides=self.sides, rotation=self.rotation,
                      opacity=self.opacity)
        if self.fill is None and (self.stroke is None or self.stroke_width <= 0):
            ctx.warn("Une forme sans remplissage ni contour n'affiche rien.")
        ctx.doc.layers.append(layer)
        self._finish(ctx, layer)
        return f"Forme « {layer.name} » ajoutée"


def _line_layer(ctx: OpContext, start, end, color: str, width: float, arrow: bool) -> Layer:
    from app.shape_item import shape_from_drag
    if (start[0], start[1]) == (end[0], end[1]):
        raise invalid("Une ligne a besoin de deux points différents.")
    layer = shape_from_drag("arrow" if arrow else "line", (start[0], start[1]), (end[0], end[1]), False, color.upper())
    layer.stroke_width = width
    layer.name = "Flèche" if arrow else "Ligne"
    layer.normalize_shape_fields()
    ctx.doc.layers.append(layer)
    return layer


class AddLine(_Added):
    """A straight line or arrow from ``start`` to ``end`` (document pixels). Placement fields are ignored."""

    op: Literal["add_line"]
    start: Annotated[list[Coord], Field(min_length=2, max_length=2)]
    end: Annotated[list[Coord], Field(min_length=2, max_length=2)]
    color: Hex = "#000000"
    width: Annotated[float, Field(gt=0, le=500, allow_inf_nan=False)] = 6
    arrow: bool = False
    opacity: Opacity = 1

    def run(self, ctx):
        layer = _line_layer(ctx, self.start, self.end, self.color, self.width, self.arrow)
        layer.opacity = self.opacity
        _register(ctx, layer, self.ref)
        if self.name:
            layer.name = self.name
        stack(ctx, layer, self.above, self.below, self.folder)
        return f"{layer.name} ajoutée"


def _auto_anchors(a: Box, b: Box) -> tuple[str, str]:
    dx, dy = b.cx - a.cx, b.cy - a.cy
    if abs(dx) >= abs(dy):
        return ("right", "left") if dx >= 0 else ("left", "right")
    return ("bottom", "top") if dy >= 0 else ("top", "bottom")


class Connect(_Added):
    """A line or arrow between two layers, from an anchor of the visual bounds of one to an anchor of the other."""

    op: Literal["connect"]
    from_layer: LayerId
    to_layer: LayerId
    from_anchor: Anchor | None = None
    to_anchor: Anchor | None = None
    gap: Gap = 0
    color: Hex = "#000000"
    width: Annotated[float, Field(gt=0, le=500, allow_inf_nan=False)] = 6
    arrow: bool = False

    def run(self, ctx):
        first, second = ctx.layer(self.from_layer), ctx.layer(self.to_layer)
        a, b = ctx.bounds(first), ctx.bounds(second)
        auto = _auto_anchors(a, b)
        start = a.point(self.from_anchor or auto[0])
        end = b.point(self.to_anchor or auto[1])
        length = ((end[0] - start[0]) ** 2 + (end[1] - start[1]) ** 2) ** 0.5
        if length <= 2 * abs(self.gap) or length == 0:
            raise invalid("Les deux points à relier sont confondus ou trop proches pour l'écart demandé.")
        ux, uy = (end[0] - start[0]) / length, (end[1] - start[1]) / length
        start = (start[0] + ux * self.gap, start[1] + uy * self.gap)
        end = (end[0] - ux * self.gap, end[1] - uy * self.gap)
        layer = _line_layer(ctx, start, end, self.color, self.width, self.arrow)
        _register(ctx, layer, self.ref)
        layer.name = self.name or f"Lien {first.name} → {second.name}"[:MAX_NAME_CHARS]
        stack(ctx, layer, self.above, self.below, self.folder)
        return f"« {first.name} » relié à « {second.name} »"


class _Around(_Added):
    around: Layers
    padding: Annotated[float, Field(ge=-MAX_DIMENSION, le=MAX_DIMENSION, allow_inf_nan=False)] = 12
    radius: Annotated[float, Field(ge=0, le=MAX_DIMENSION, allow_inf_nan=False)] = 0
    opacity: Opacity = 1

    def _box(self, ctx: OpContext, stroke: float = 0) -> tuple[list[Layer], Layer, Box]:
        targets = ctx.layers(self.around)
        box = ctx.measurer.group_bounds(targets).padded(self.padding + stroke / 2)
        if box.w < 1 or box.h < 1:
            raise invalid("Le cadre serait vide : le remplissage est trop négatif.")
        layer = Layer(kind="shape", shape_type="rectangle", x=box.x, y=box.y, shape_width=box.w, shape_height=box.h,
                      corner_radius=self.radius, opacity=self.opacity)
        ctx.doc.layers.append(layer)
        return targets, layer, box

    def _stack_near(self, ctx: OpContext, layer: Layer, targets: list[Layer], below: bool) -> None:
        if self.above or self.below or self.folder:
            stack(ctx, layer, self.above, self.below, self.folder)
            return
        order = {item.id: index for index, item in enumerate(ctx.doc.layers)}
        anchor = min(targets, key=lambda item: order[item.id]) if below else max(targets, key=lambda item: order[item.id])
        ctx.doc.move_layer(layer.id, anchor.id, not below, anchor.folder)


class AddFrame(_Around):
    """An outline rectangle around layers (default: just above them), optionally filled."""

    op: Literal["add_frame"]
    color: Hex = "#B87333"
    width: Annotated[float, Field(gt=0, le=500, allow_inf_nan=False)] = 6
    fill: Hex | None = None

    def run(self, ctx):
        targets, layer, _box = self._box(ctx, self.width)
        layer.stroke_color, layer.stroke_width, layer.fill_color = self.color.upper(), self.width, hex_up(self.fill)
        layer.name = self.name or "Cadre"
        layer.normalize_shape_fields()
        _register(ctx, layer, self.ref)
        self._stack_near(ctx, layer, targets, below=False)
        return f"Cadre ajouté autour de {len(targets)} calque(s)"


class AddBackdrop(_Around):
    """A filled, optionally semi-transparent rectangle behind layers (default: just below them)."""

    op: Literal["add_backdrop"]
    color: Hex = "#000000"
    opacity: Opacity = 0.6

    def run(self, ctx):
        targets, layer, _box = self._box(ctx)
        layer.fill_color, layer.stroke_color, layer.stroke_width = self.color.upper(), None, 0.0
        layer.name = self.name or "Fond"
        layer.normalize_shape_fields()
        _register(ctx, layer, self.ref)
        self._stack_near(ctx, layer, targets, below=True)
        return f"Fond ajouté derrière {len(targets)} calque(s)"


class DuplicateLayer(Op):
    """Copy a layer (the copy shares the same image data) and shift the copy by dx, dy."""

    op: Literal["duplicate_layer"]
    layer: LayerId
    ref: Ref | None = None
    name: Name | None = None
    dx: Coord = 25
    dy: Coord = 25

    def run(self, ctx):
        source = ctx.editable(ctx.layer(self.layer))
        copy = ctx.doc.duplicate_layer(source.id)
        _register(ctx, copy, self.ref)
        copy.x, copy.y = source.x + self.dx, source.y + self.dy
        if self.name:
            copy.name = self.name
        return f"« {source.name} » dupliqué"


# --- Changing layers ------------------------------------------------------------------------


class UpdateLayer(Op):
    """Common properties of a layer. A locked layer only accepts ``locked: false``."""

    op: Literal["update_layer"]
    layer: LayerId
    name: Name | None = None
    visible: bool | None = None
    locked: bool | None = None
    opacity: Opacity | None = None
    flip_horizontal: bool | None = None
    flip_vertical: bool | None = None
    lock_ratio: bool | None = None
    template_role: Literal["fixed", "replaceable_text", "replaceable_image"] | None = None

    def run(self, ctx):
        layer = ctx.layer(self.layer)
        changes = self.model_dump(exclude={"op", "layer", "locked"}, exclude_none=True)
        if layer.locked and changes:
            ctx.editable(layer)
        if not changes and self.locked is None:
            raise invalid("update_layer : aucune propriété à modifier.")
        if self.locked is not None:
            layer.locked = self.locked
        flips = {"flip_horizontal", "flip_vertical"} & changes.keys()
        if flips and layer.kind == "shape":
            raise invalid("Les formes ne se retournent pas ; modifiez-les avec update_shape.")
        for key, value in changes.items():
            setattr(layer, key, value)
        ctx.touch(layer)
        properties = sorted({*changes, *(["locked"] if self.locked is not None else [])})
        return f"Calque « {layer.name} » modifié ({', '.join(properties)})"


class UpdateText(_TextStyle, Op):
    """Change the properties of a text layer. ``background: null`` leaves it unchanged; use remove_background."""

    op: Literal["update_text"]
    layer: LayerId
    text: Annotated[str, StringConstraints(min_length=1, max_length=MAX_TEXT_CHARS)] | None = None
    remove_background: bool = False

    def run(self, ctx):
        layer = ctx.layer(self.layer)
        if layer.kind != "text":
            raise invalid(f"« {layer.name} » n'est pas un calque de texte.")
        ctx.editable(layer)
        if self.text is not None:
            layer.text = self.text
        _style_text(layer, self)
        if self.remove_background:
            layer.text_background = None
        _warn_font(ctx, layer)
        return f"Texte « {layer.name} » modifié"


class UpdateShape(Op):
    """Change the geometry and colours of a shape layer (``fill``/``stroke`` accept ``"none"``)."""

    op: Literal["update_shape"]
    layer: LayerId
    shape: Literal["rectangle", "ellipse", "polygon", "line", "arrow", "speech", "thought", "banner"] | None = None
    width: Length | None = None
    height: Length | None = None
    fill: Hex | Literal["none"] | None = None
    stroke: Hex | Literal["none"] | None = None
    stroke_width: Annotated[float, Field(ge=0, le=500, allow_inf_nan=False)] | None = None
    corner_radius: Annotated[float, Field(ge=0, le=MAX_DIMENSION, allow_inf_nan=False)] | None = None
    sides: Annotated[int, Field(ge=3, le=24)] | None = None

    def run(self, ctx):
        layer = ctx.layer(self.layer)
        if layer.kind != "shape":
            raise invalid(f"« {layer.name} » n'est pas une forme.")
        ctx.editable(layer)
        for field, target in (("shape", "shape_type"), ("width", "shape_width"), ("height", "shape_height"),
                              ("stroke_width", "stroke_width"), ("corner_radius", "corner_radius"),
                              ("sides", "polygon_sides")):
            value = getattr(self, field)
            if value is not None:
                setattr(layer, target, value)
        for field, target in (("fill", "fill_color"), ("stroke", "stroke_color")):
            value = getattr(self, field)
            if value is not None:
                setattr(layer, target, None if value == "none" else value.upper())
        layer.normalize_shape_fields()
        return f"Forme « {layer.name} » modifiée"


class Move(Op):
    """Move layers. ``x``/``y`` put the ``anchor`` point of their joint visual bounds there; ``dx``/``dy`` shift."""

    op: Literal["move"]
    layers: Layers
    x: Coord | None = None
    y: Coord | None = None
    anchor: Anchor = "top_left"
    dx: Coord | None = None
    dy: Coord | None = None

    @model_validator(mode="after")
    def _target(self):
        absolute = self.x is not None or self.y is not None
        relative = self.dx is not None or self.dy is not None
        if absolute == relative:
            raise ValueError("move : donnez x et/ou y, ou bien dx et/ou dy")
        return self

    def run(self, ctx):
        layers = [ctx.editable(layer) for layer in ctx.layers(self.layers)]
        if self.dx is not None or self.dy is not None:
            dx, dy = self.dx or 0.0, self.dy or 0.0
        else:
            box = ctx.measurer.group_bounds(layers)
            px, py = box.point(self.anchor)
            dx = self.x - px if self.x is not None else 0.0
            dy = self.y - py if self.y is not None else 0.0
        for layer in layers:
            translate(layer, dx, dy)
        return f"{len(layers)} calque(s) déplacé(s) de ({dx:.2f}, {dy:.2f})"


class Resize(Op):
    """Resize layers: ``width``/``height`` set the unrotated displayed size, ``scale`` multiplies the current size."""

    op: Literal["resize"]
    layers: Layers
    width: Length | None = None
    height: Length | None = None
    scale: Annotated[float, Field(gt=0, le=MAX_SCALE, allow_inf_nan=False)] | None = None
    keep: Anchor = "top_left"

    @model_validator(mode="after")
    def _target(self):
        if (self.scale is None) == (self.width is None and self.height is None):
            raise ValueError("resize : donnez width et/ou height, ou bien scale")
        return self

    def run(self, ctx):
        for layer in ctx.layers(self.layers):
            ctx.editable(layer)

            def change(layer=layer):
                if self.scale is not None:
                    check_scale(layer, layer.sx * self.scale, layer.sy * self.scale)
                    layer.sx, layer.sy = layer.sx * self.scale, layer.sy * self.scale
                else:
                    set_size(ctx, layer, self.width, self.height)
            keep_anchor(ctx, layer, self.keep, change)
        return f"{len(self.layers)} calque(s) redimensionné(s)"


class Rotate(Op):
    """Set (or add to) the rotation in degrees, clockwise. By default around the visual centre of each layer."""

    op: Literal["rotate"]
    layers: Layers
    angle: Angle
    relative: bool = False
    about: Literal["center", "origin"] = "center"

    def run(self, ctx):
        for layer in ctx.layers(self.layers):
            ctx.editable(layer)

            def change(layer=layer):
                layer.rotation = (layer.rotation + self.angle) if self.relative else self.angle
            if self.about == "center":
                keep_anchor(ctx, layer, "center", change)
            else:
                change()
        return f"{len(self.layers)} calque(s) pivoté(s)"


class Reorder(Op):
    """Change the stacking order, or the folder. ``to`` goes to the top/bottom of the whole stack (out of folders)."""

    op: Literal["reorder"]
    layer: LayerId
    to: Literal["top", "bottom", "up", "down"] | None = None
    above: LayerId | None = None
    below: LayerId | None = None
    folder: LayerId | None = None
    steps: Annotated[int, Field(ge=1, le=1000)] = 1

    @model_validator(mode="after")
    def _one(self):
        if sum(value is not None for value in (self.to, self.above, self.below)) > 1:
            raise ValueError("reorder : un seul de to, above, below")
        if self.to is None and self.above is None and self.below is None and self.folder is None:
            raise ValueError("reorder : to, above, below ou folder est requis")
        return self

    def run(self, ctx):
        layer = ctx.editable(ctx.layer(self.layer))
        doc = ctx.doc
        before = ([item.id for item in doc.layers], layer.folder)
        if self.to in ("up", "down"):
            for _ in range(self.steps):
                if not doc.reorder_layer(layer.id, 1 if self.to == "up" else -1):
                    break
        elif self.to in ("top", "bottom"):
            doc.move_layer(layer.id, None, self.to == "top", ctx.folder_id(self.folder) if self.folder else None)
        elif self.above or self.below:
            anchor = ctx.layer((self.above or self.below) or "")
            if anchor.id == layer.id:
                raise invalid("Un calque ne peut pas être placé par rapport à lui-même.")
            doc.move_layer(layer.id, anchor.id, bool(self.above),
                           ctx.folder_id(self.folder) if self.folder else anchor.folder)
        else:
            doc.move_layer(layer.id, layer.id, True, ctx.folder_id(self.folder or ""))
        changed = before != ([item.id for item in doc.layers], layer.folder)
        return f"« {layer.name} » " + ("déplacé dans l'ordre d'affichage" if changed else "inchangé (déjà à cette place)")


class DeleteLayers(Op):
    """Remove layers from the copy being edited (the source project file is never touched)."""

    op: Literal["delete_layers"]
    layers: Layers

    def run(self, ctx):
        layers = [ctx.editable(layer) for layer in ctx.layers(self.layers)]
        removed = ctx.doc.remove_layers([layer.id for layer in layers])
        ctx.deleted.extend(layer.id for layer in layers)
        ctx.modified[:] = [item for item in ctx.modified if item not in ctx.deleted]
        return f"{removed} calque(s) supprimé(s)"


# --- Folders --------------------------------------------------------------------------------


class CreateFolder(Op):
    """Group layers into a new folder placed where the topmost of them was."""

    op: Literal["create_folder"]
    layers: Layers
    name: Name = "Dossier"
    ref: Ref | None = None

    def run(self, ctx):
        layers = ctx.layers(self.layers)
        folder = ctx.doc.create_folder([layer.id for layer in layers], self.name)
        folder.id, previous = ctx.new_id(self.ref), folder.id
        for layer in ctx.doc.layers:
            if layer.folder == previous:
                layer.folder = folder.id
                ctx.touch(layer)
        return f"Dossier « {folder.name} » créé ({len(layers)} calque(s))"


class UpdateFolder(Op):
    op: Literal["update_folder"]
    folder: LayerId
    name: Name | None = None
    visible: bool | None = None
    collapsed: bool | None = None

    def run(self, ctx):
        folder = ctx.doc.folder(ctx.folder_id(self.folder))
        assert folder is not None
        changes = self.model_dump(exclude={"op", "folder"}, exclude_none=True)
        if not changes:
            raise invalid("update_folder : aucune propriété à modifier.")
        for key, value in changes.items():
            setattr(folder, key, value)
        return f"Dossier « {folder.name} » modifié"


class DissolveFolder(Op):
    """Remove a folder and keep its layers in place at the top level."""

    op: Literal["dissolve_folder"]
    folder: LayerId

    def run(self, ctx):
        folder_id = ctx.folder_id(self.folder)
        for layer in ctx.doc.folder_members(folder_id):
            ctx.touch(layer)
        ctx.doc.dissolve_folder(folder_id)
        return "Dossier dissous"


class MoveFolder(Op):
    """Move a whole folder above/below a layer or to the top/bottom of the stack."""

    op: Literal["move_folder"]
    folder: LayerId
    to: Literal["top", "bottom"] | None = None
    above: LayerId | None = None
    below: LayerId | None = None

    @model_validator(mode="after")
    def _one(self):
        if sum(value is not None for value in (self.to, self.above, self.below)) != 1:
            raise ValueError("move_folder : un seul de to, above, below")
        return self

    def run(self, ctx):
        folder_id = ctx.folder_id(self.folder)
        anchor = ctx.layer((self.above or self.below) or "").id if (self.above or self.below) else None
        moved = ctx.doc.move_folder(folder_id, anchor, bool(self.above) if anchor else self.to == "top")
        return "Dossier déplacé" if moved else "Dossier inchangé"


# --- Layout ---------------------------------------------------------------------------------


def _reference(ctx: OpContext, to: str, layers: list[Layer]) -> Box:
    if to == "canvas":
        return Box(0, 0, ctx.doc.width, ctx.doc.height)
    if to == "selection":
        return ctx.measurer.group_bounds(layers)
    other = ctx.layer(to)
    if any(other.id == layer.id for layer in layers):
        raise invalid("Le calque de référence ne peut pas être aussi dans la liste à aligner.")
    return ctx.bounds(other)


class Align(Op):
    """Align the visual bounds of layers to the canvas, to their joint bounds ("selection") or to another layer."""

    op: Literal["align"]
    layers: Layers
    to: LayerId | Literal["canvas", "selection"] = "canvas"
    horizontal: Literal["left", "center", "right"] | None = None
    vertical: Literal["top", "middle", "bottom"] | None = None
    margin: Annotated[float, Field(ge=0, le=MAX_DIMENSION, allow_inf_nan=False)] = 0

    @model_validator(mode="after")
    def _axis(self):
        if self.horizontal is None and self.vertical is None:
            raise ValueError("align : horizontal et/ou vertical est requis")
        return self

    def run(self, ctx):
        layers = [ctx.editable(layer) for layer in ctx.layers(self.layers)]
        reference = _reference(ctx, self.to, layers)
        for layer in layers:
            box = ctx.bounds(layer)
            dx = dy = 0.0
            if self.horizontal == "left":
                dx = reference.x + self.margin - box.x
            elif self.horizontal == "center":
                dx = reference.cx - box.cx
            elif self.horizontal == "right":
                dx = reference.right - self.margin - box.right
            if self.vertical == "top":
                dy = reference.y + self.margin - box.y
            elif self.vertical == "middle":
                dy = reference.cy - box.cy
            elif self.vertical == "bottom":
                dy = reference.bottom - self.margin - box.bottom
            translate(layer, dx, dy)
        return f"{len(layers)} calque(s) aligné(s)"


class Distribute(Op):
    """Space layers along an axis. With ``gap`` each layer follows the previous one at that distance (the first
    stays); without it the first and last stay and the others are spread with equal gaps (3 layers or more)."""

    op: Literal["distribute"]
    layers: Annotated[list[LayerId], Field(min_length=2, max_length=MAX_NEW_LAYERS)]
    axis: Literal["x", "y"]
    gap: Gap | None = None

    def run(self, ctx):
        layers = [ctx.editable(layer) for layer in ctx.layers(self.layers)]
        horizontal = self.axis == "x"
        boxes = {layer.id: ctx.bounds(layer) for layer in layers}
        layers.sort(key=lambda layer: boxes[layer.id].x if horizontal else boxes[layer.id].y)

        def size(layer):
            return boxes[layer.id].w if horizontal else boxes[layer.id].h

        def start(layer):
            return boxes[layer.id].x if horizontal else boxes[layer.id].y
        gap = self.gap
        if gap is None:
            if len(layers) < 3:
                raise invalid("distribute : sans gap, il faut au moins 3 calques.")
            span = start(layers[-1]) + size(layers[-1]) - start(layers[0])
            gap = (span - sum(size(layer) for layer in layers)) / (len(layers) - 1)
        position = start(layers[0])
        for layer in layers:
            shift = position - start(layer)
            translate(layer, shift if horizontal else 0.0, 0.0 if horizontal else shift)
            position += size(layer) + gap
        return f"{len(layers)} calque(s) répartis (écart {gap:.2f} px)"


class Place(Op):
    """Put a layer beside another one: ``side`` is where it goes relative to ``relative_to`` (visual bounds)."""

    op: Literal["place"]
    layer: LayerId
    relative_to: LayerId
    side: Literal["right", "left", "above", "below"]
    gap: Gap = 0
    align: Literal["start", "center", "end"] = "center"

    def run(self, ctx):
        layer = ctx.editable(ctx.layer(self.layer))
        other = ctx.layer(self.relative_to)
        if other.id == layer.id:
            raise invalid("Un calque ne peut pas être placé par rapport à lui-même.")
        box, ref = ctx.bounds(layer), ctx.bounds(other)
        if self.side in ("right", "left"):
            x = ref.right + self.gap if self.side == "right" else ref.x - self.gap - box.w
            y = {"start": ref.y, "center": ref.cy - box.h / 2, "end": ref.bottom - box.h}[self.align]
        else:
            y = ref.bottom + self.gap if self.side == "below" else ref.y - self.gap - box.h
            x = {"start": ref.x, "center": ref.cx - box.w / 2, "end": ref.right - box.w}[self.align]
        translate(layer, x - box.x, y - box.y)
        return f"« {layer.name} » placé à {self.side} de « {other.name} »"


class BoxArea(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x: Coord
    y: Coord
    width: Length
    height: Length


class FitInBox(Op):
    """Scale each layer uniformly so that its visual bounds fit a box, and centre it there."""

    op: Literal["fit_in_box"]
    layers: Layers
    box: BoxArea | Literal["canvas"] = "canvas"
    margin: Annotated[float, Field(ge=0, le=MAX_DIMENSION, allow_inf_nan=False)] = 0
    allow_upscale: bool = True

    def run(self, ctx):
        area = (Box(0, 0, ctx.doc.width, ctx.doc.height) if self.box == "canvas"
                else Box(self.box.x, self.box.y, self.box.width, self.box.height)).padded(-self.margin)
        if area.w < 1 or area.h < 1:
            raise invalid("La zone est trop petite pour la marge demandée.")
        for layer in ctx.layers(self.layers):
            ctx.editable(layer)
            box = ctx.bounds(layer)
            if box.w <= 0 or box.h <= 0:
                raise invalid(f"« {layer.name} » n'a pas de surface visible à ajuster.")
            factor = min(area.w / box.w, area.h / box.h)
            if not self.allow_upscale:
                factor = min(factor, 1.0)
            check_scale(layer, layer.sx * factor, layer.sy * factor)
            layer.sx, layer.sy = layer.sx * factor, layer.sy * factor
            fitted = ctx.bounds(layer)
            translate(layer, area.cx - fitted.cx, area.cy - fitted.cy)
        return f"{len(self.layers)} calque(s) ajusté(s) dans la zone"


class SetCanvas(Op):
    """Change the canvas size and/or background. Layers keep their place relative to ``anchor`` of the old canvas."""

    op: Literal["set_canvas"]
    width: Annotated[int, Field(ge=1, le=MAX_DIMENSION)] | None = None
    height: Annotated[int, Field(ge=1, le=MAX_DIMENSION)] | None = None
    background: Hex | Literal["transparent", "white", "black"] | None = None
    anchor: Anchor = "top_left"

    def run(self, ctx):
        if self.width is None and self.height is None and self.background is None:
            raise invalid("set_canvas : width, height ou background est requis.")
        doc = ctx.doc
        width, height = self.width or doc.width, self.height or doc.height
        if width * height > MAX_DOCUMENT_PIXELS:
            raise ToolError("limit_exceeded", f"Canevas trop grand : {MAX_DOCUMENT_PIXELS // 1_000_000} millions de pixels au plus.")
        fx, fy = ANCHORS[self.anchor]
        dx, dy = (width - doc.width) * fx, (height - doc.height) * fy
        for layer in doc.layers:
            translate(layer, dx, dy)
        doc.width, doc.height = width, height
        if self.background is not None:
            doc.background = background_value(self.background)
        return f"Canevas {width} × {height} px"


def background_value(value: str) -> str | None:
    return {"transparent": None, "white": "#FFFFFF", "black": "#000000"}.get(value, value.upper() if value else None)


# --- Text and images ------------------------------------------------------------------------


class ReplaceText(Op):
    """Replace a string in the text of text layers (all of them, or the listed ones)."""

    op: Literal["replace_text"]
    find: Annotated[str, StringConstraints(min_length=1, max_length=MAX_TEXT_CHARS)]
    replace: Annotated[str, StringConstraints(max_length=MAX_TEXT_CHARS)]
    layers: Layers | None = None
    case_sensitive: bool = True
    require_match: bool = False

    def run(self, ctx):
        targets = ctx.layers(self.layers) if self.layers else [layer for layer in ctx.doc.layers if layer.kind == "text"]
        pattern = re.compile(re.escape(self.find), 0 if self.case_sensitive else re.IGNORECASE)
        count = changed = 0
        for layer in targets:
            if layer.kind != "text":
                raise invalid(f"« {layer.name} » n'est pas un calque de texte.")
            text, found = pattern.subn(lambda _match: self.replace, layer.text)
            if found:
                ctx.editable(layer)
                layer.text, count, changed = text[:MAX_TEXT_CHARS], count + found, changed + 1
        if count == 0:
            if self.require_match:
                raise ToolError("not_found", f"Aucun texte ne contient « {self.find} ».")
            ctx.warn(f"replace_text : « {self.find} » n'a été trouvé dans aucun texte.")
        return f"{count} remplacement(s) dans {changed} calque(s)"


class ReplaceImage(Op):
    """Swap the picture of an image layer. Its retouches and mask are dropped (they belong to the old pixels).

    ``keep``: ``size`` keeps the displayed size and centre, ``scale`` keeps the scales and centre, ``none`` only
    keeps the position of the top-left corner."""

    op: Literal["replace_image"]
    layer: LayerId
    path: Path_
    keep: Literal["size", "scale", "none"] = "size"

    def run(self, ctx):
        layer = ctx.editable(ctx.layer(self.layer))
        if layer.kind != "image":
            raise invalid(f"« {layer.name} » n'est pas un calque image.")
        contents, _stem = ctx.read_image(self.path)
        scratch = Document(1, 1)
        try:
            fresh = scratch.add_image_bytes(contents, layer.name, center=False)
        except ValueError as exc:
            raise invalid(str(exc)) from exc
        old_center = ctx.bounds(layer).point("center")
        old_size = ctx.measurer.nominal_size(layer)
        if layer.mask or layer.color_fills or layer.eraser_strokes or layer.color_replacements:
            ctx.warn(f"« {layer.name} » : retouches et masque supprimés avec l'ancienne image.")
        ctx.doc.assets.update(scratch.assets)
        layer.asset, layer.animation, layer.frame_durations = fresh.asset, fresh.animation, list(fresh.frame_durations)
        layer.mask, layer.color_fills, layer.eraser_strokes, layer.color_replacements = None, [], [], {}
        ctx.measurer = Measurer(ctx.doc)
        if self.keep == "size":
            layer.sx = layer.sy = 1.0
            new_w, new_h = ctx.measurer.nominal_size(layer)
            check_scale(layer, old_size[0] / new_w, old_size[1] / new_h)
            layer.sx, layer.sy = old_size[0] / new_w, old_size[1] / new_h
        if self.keep in ("size", "scale"):
            new_center = ctx.bounds(layer).point("center")
            translate(layer, old_center[0] - new_center[0], old_center[1] - new_center[1])
        return f"Image de « {layer.name} » remplacée"


def _pixel_layer(ctx: OpContext, layer_id: str) -> Layer:
    layer = ctx.layer(layer_id)
    if layer.kind != "image":
        raise invalid(f"« {layer.name} » n'est pas un calque image.")
    if layer.is_animated:
        raise invalid(f"« {layer.name} » est animé : les retouches au pixel sont refusées, comme dans l'éditeur.")
    return ctx.editable(layer)


class RemoveColor(Op):
    """Hide a background with a non-destructive mask. Without ``color``: the area touching the borders that is close
    to the dominant border colour. With ``color``: every pixel close to it. The source image is not modified."""

    op: Literal["remove_color"]
    layer: LayerId
    color: Hex | None = None
    tolerance: Annotated[int, Field(ge=0, le=255)] = 32
    feather: Annotated[float, Field(ge=0, le=20, allow_inf_nan=False)] = 0

    def run(self, ctx):
        layer = _pixel_layer(ctx, self.layer)
        g = gfx()
        image = g.render_layer_edits(layer, ctx.doc)
        if self.color is None:
            from app.background import border_colour_mask
            keep = border_colour_mask(image, self.tolerance, self.feather)
        else:
            value = tuple(int(self.color[i:i + 2], 16) for i in (1, 3, 5))
            keep = ImageChops.invert(selection.similar_colour(image, (*value, 255), self.tolerance))
        existing = selection.decode(ctx.doc.assets[layer.mask]) if layer.mask else None
        if existing is not None and existing.size != keep.size:
            existing = existing.resize(keep.size, Image.Resampling.NEAREST)
        combined = keep if existing is None else ImageChops.multiply(existing, keep)
        asset = new_id()
        ctx.doc.assets[asset] = selection.encode(combined)
        layer.mask = asset
        hidden = keep.point([255] + [0] * 255).getbbox() is not None
        if not hidden:
            ctx.warn(f"remove_color : aucun pixel masqué sur « {layer.name} ».")
        return f"Fond retiré de « {layer.name} » (masque non destructif)"


class ReplaceColor(Op):
    """Recolour every pixel close to ``from_color`` (a non-destructive colour fill replayed at render time)."""

    op: Literal["replace_color"]
    layer: LayerId
    from_color: Hex
    to_color: Hex
    tolerance: Annotated[int, Field(ge=0, le=255)] = 0
    preserve_shading: bool = False

    def run(self, ctx):
        layer = _pixel_layer(ctx, self.layer)
        layer.color_fills = [*layer.color_fills, {
            "mode": "global", "source": self.from_color.upper(), "target": self.to_color.upper(), "x": -1, "y": -1,
            "tolerance": self.tolerance, "preserve_shading": self.preserve_shading,
            "after_strokes": len(layer.eraser_strokes)}]
        return f"Couleur remplacée sur « {layer.name} »"


class TrimTransparent(Op):
    """Crop an image layer to its visible pixels without moving them (lossless, retouches replayed identically)."""

    op: Literal["trim_transparent"]
    layer: LayerId

    def run(self, ctx):
        layer = _pixel_layer(ctx, self.layer)
        g = gfx()
        visible = g.render_layer_with_mask(layer, ctx.doc)
        box = alpha_bounds(visible)
        if box is None:
            raise invalid(f"« {layer.name} » est entièrement transparent : rien à rogner.")
        if box == (0, 0, visible.width, visible.height):
            return f"« {layer.name} » n'a pas de marge transparente"
        try:
            trimmed, assets = g.crop_image_layer(layer, ctx.doc, box)
        except ValueError as exc:
            raise invalid(str(exc)) from exc
        ctx.doc.assets.update(assets)
        ctx.doc.layers[ctx.doc.layers.index(layer)] = trimmed
        ctx.measurer = Measurer(ctx.doc)
        return f"« {layer.name} » rogné à {box[2] - box[0]} × {box[3] - box[1]} px"


_OPS = (AddImage, AddAnimation, AddText, AddTitle, AddCaption, AddBullets, AddShape, AddLine, Connect, AddFrame,
        AddBackdrop, DuplicateLayer, UpdateLayer, UpdateText, UpdateShape, Move, Resize, Rotate, Reorder, DeleteLayers,
        CreateFolder, UpdateFolder, DissolveFolder, MoveFolder, Align, Distribute, Place, FitInBox, SetCanvas,
        ReplaceText, ReplaceImage, RemoveColor, ReplaceColor, TrimTransparent)
Operation = Annotated[Union[_OPS], Field(discriminator="op")]  # noqa: UP007 - built from a tuple
OPERATIONS = TypeAdapter(list[Operation])
OPERATION_NAMES = sorted(cls.model_fields["op"].annotation.__args__[0] for cls in _OPS)


def parse_operations(raw: object) -> list[Op]:
    """Validate a list of operations (as JSON); unknown properties and wrong values are refused with the position."""
    if not isinstance(raw, list):
        raise invalid("operations doit être une liste.")
    if len(raw) > MAX_OPERATIONS:
        raise ToolError("limit_exceeded", f"{MAX_OPERATIONS} opérations au plus par lot.")
    from pydantic import ValidationError
    try:
        return OPERATIONS.validate_python(raw)  # type: ignore[return-value]
    except ValidationError as error:
        problems = []
        for item in error.errors()[:8]:
            location = [part for part in item["loc"] if not (isinstance(part, str) and part[:1].isupper())]
            problems.append({"at": ".".join(str(part) for part in location), "problem": item["msg"]})
        raise ToolError("invalid_input", "Opérations invalides : "
                        + "; ".join(f"{p['at']}: {p['problem']}" for p in problems),
                        {"problems": problems, "known_operations": OPERATION_NAMES}) from None


def run_operations(ctx: OpContext, operations: list[Op]) -> list[dict]:
    """Apply operations in order to ``ctx.doc``. The first failure stops the batch and is reported in its report."""
    reports: list[dict] = []
    for index, operation in enumerate(operations):
        ctx.index = index
        ctx.created, ctx.modified, ctx.deleted, ctx.warnings = [], [], [], []
        entry: dict = {"index": index, "op": operation.op}  # type: ignore[attr-defined]
        try:
            entry["summary"] = operation.run(ctx)
            if len(ctx.doc.layers) > MAX_LAYERS:
                raise ToolError("limit_exceeded", f"Un projet compte {MAX_LAYERS} calques au plus.")
            ctx.doc.normalize_folders()
            entry["ok"] = True
        except ToolError as error:
            entry.update(ok=False, error=error.to_dict())
        except ValueError as error:
            entry.update(ok=False, error={"code": "invalid_input", "message": str(error)})
        except Exception as error:  # noqa: BLE001 - reported with its position, never with a traceback
            LOG.exception("operation %s (%d) failed", entry["op"], index)
            entry.update(ok=False, error={"code": "internal",
                                          "message": f"Erreur inattendue ({type(error).__name__}) ; voir le journal."})
        if ctx.created:
            entry["created"] = list(ctx.created)
        if ctx.modified:
            entry["modified"] = list(ctx.modified)
        if ctx.deleted:
            entry["deleted"] = list(ctx.deleted)
        if ctx.warnings:
            entry["warnings"] = list(ctx.warnings)
        reports.append(entry)
        if not entry["ok"]:
            break
    return reports


def copy_for_editing(document: Document) -> Document:
    """Independent copy of a document: layers, folders and the asset table (image bytes are shared, never edited)."""
    return document.clone()

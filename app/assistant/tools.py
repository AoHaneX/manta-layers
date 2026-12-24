"""The tools of the assistant interface: one registry shared by the MCP server and the command line.

Every tool is a pydantic model of its parameters (unknown properties are refused), a permission (``read`` or
``write``) and a handler returning plain data, with optional images. Writing tools create new files only, and
do nothing but describe what they would do until ``confirm`` is true.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from app import __version__
from app.model import MAX_DIMENSION, MAX_DOCUMENT_PIXELS, MAX_LAYERS, Document, Layer
from app.paths import safe_file_stem
from app.timeline import document_duration, export_segments

from . import CONTRACT_VERSION, limits
from .access import PROJECT_SUFFIX, Access
from .errors import ToolError, invalid
from .geometry import ANCHORS, Box, Measurer, font_report
from .ops import OPERATION_NAMES, OPERATIONS, Op, OpContext, background_value, parse_operations, run_operations
from .project import Loaded, layer_detail, layer_row, load_project, project_info, save_new_project, validate_project
from .render import (
    check_canvas,
    inline_png,
    render_box,
    render_full,
    render_layer,
    render_reduced,
    with_matte,
    write_animation,
    write_still,
)

ReadPath = Annotated[str, StringConstraints(min_length=1, max_length=1024),
                     Field(json_schema_extra={"x-path": "read"}, description="Absolute path (allowed folder).")]
WritePath = Annotated[str, StringConstraints(min_length=1, max_length=1024),
                      Field(json_schema_extra={"x-path": "write"}, description="Absolute path of a NEW file.")]
WriteDir = Annotated[str, StringConstraints(min_length=1, max_length=1024),
                     Field(json_schema_extra={"x-path": "write"}, description="Absolute folder for the results.")]
LayerRef = Annotated[str, StringConstraints(min_length=1, max_length=80)]
Hex = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]
Matte = Literal["checker", "white", "black", "none"]
Side = Annotated[int, Field(ge=16, le=limits.MAX_PREVIEW_SIDE)]
Confirm = Annotated[bool, Field(description="false (default): only describe what would be written. "
                                "true: write, after the user has seen the plan and agreed.")]

OPERATIONS_DESCRIPTION = (
    "Editing operations applied in order to a copy: objects with an \"op\" (see mantalayers_describe_operations "
    "for every operation and its parameters). Unknown properties are refused. Use ref on an operation that creates "
    "something and \"@ref\" in later operations to refer to it.")
OperationsList = Annotated[
    list[dict[str, Any]],
    Field(max_length=limits.MAX_OPERATIONS, description=OPERATIONS_DESCRIPTION,
          json_schema_extra={"items": {"type": "object", "required": ["op"],
                                       "properties": {"op": {"type": "string", "enum": OPERATION_NAMES}}}}),
]


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass
class ToolResult:
    data: dict
    images: list[tuple[str, bytes]] = field(default_factory=list)  # (mime type, bytes)


@dataclass
class Tool:
    name: str
    description: str
    params: type[BaseModel]
    permission: Literal["read", "write"]
    handler: Callable[[Access, Any], ToolResult | dict]

    def input_schema(self) -> dict:
        return _compact(self.params.model_json_schema())


def _compact(schema: Any) -> Any:
    """Drop the titles of a JSON schema: they cost tokens and tell a model nothing."""
    if isinstance(schema, dict):
        return {key: (({name: _compact(value) for name, value in item.items()} if key == "properties" else _compact(item)))
                for key, item in schema.items() if key != "title"}
    if isinstance(schema, list):
        return [_compact(item) for item in schema]
    return schema


# --- Batches --------------------------------------------------------------------------------


@dataclass
class Batch:
    document: Document
    ctx: OpContext
    operations: list[Op]
    reports: list[dict]
    ok: bool
    source_sha256: str


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def plan_fingerprint(source_sha256: str, operations: list[Op]) -> str:
    payload = {"source": source_sha256, "operations": [op.model_dump(mode="json") for op in operations]}
    return hashlib.sha256(_canonical(payload).encode()).hexdigest()


def run_batch(access: Access, document: Document, source_sha256: str, raw_operations: object,
              seed_extra: str = "") -> Batch:
    """Validate ``raw_operations``, then apply them to an independent copy of ``document``."""
    operations = parse_operations(raw_operations)
    seed = hashlib.sha256(f"{source_sha256}|{seed_extra}".encode()).hexdigest()
    ctx = OpContext(document.clone(), access, seed)
    reports = run_operations(ctx, operations)
    ok = len(reports) == len(operations) and all(report["ok"] for report in reports)
    if ok and ctx.doc.width * ctx.doc.height > MAX_DOCUMENT_PIXELS:
        reports.append({"index": len(operations), "op": "(final)", "ok": False, "error": {
            "code": "limit_exceeded", "message": "Le canevas obtenu dépasse 120 millions de pixels."}})
        ok = False
    return Batch(ctx.doc, ctx, operations, reports, ok, source_sha256)


def _created_layers(batch: Batch) -> list[dict]:
    ctx = batch.ctx
    names = {identifier: ref for ref, identifier in ctx.refs.items()}
    created = [identifier for report in batch.reports for identifier in report.get("created", [])]
    canvas = Box(0, 0, ctx.doc.width, ctx.doc.height)
    rows = []
    for identifier in created:
        layer = ctx.doc.layer(identifier)
        if layer is None:
            continue  # created then deleted in the same batch
        row = layer_row(ctx.measurer, layer, ctx.doc.layers.index(layer))
        if identifier in names:
            row["ref"] = names[identifier]
        inside = canvas.intersection(ctx.measurer.bounds(layer))
        if inside is None:
            row["outside_canvas"] = True
        rows.append(row)
    return rows


def plan_data(loaded: Loaded | None, batch: Batch, source_label: str | None = None) -> dict:
    """The result of simulating a batch (also used before writing: what is shown is what is written)."""
    errors = [{"index": r["index"], "op": r["op"], **r["error"]} for r in batch.reports if not r["ok"]]
    warnings = [{"index": r["index"], "op": r["op"], "message": message}
                for r in batch.reports for message in r.get("warnings", [])]
    document = batch.document
    data: dict = {
        "valid": batch.ok,
        "source": ({"path": str(loaded.path), "sha256": loaded.sha256} if loaded else {"label": source_label}),
        "operations": batch.reports,
        "operation_count": len(batch.operations),
        "errors": errors,
        "warnings": warnings,
    }
    if batch.ok:
        data["result"] = {
            "canvas": {"width": document.width, "height": document.height,
                       "background": document.background or "transparent"},
            "layers": len(document.layers),
            "created": _created_layers(batch),
            "refs": dict(batch.ctx.refs),
        }
        for row in data["result"]["created"]:
            if row.get("outside_canvas"):
                data["warnings"].append({"layer": row["id"], "message": f"« {row['name']} » est hors du canevas."})
        data["plan_sha256"] = plan_fingerprint(batch.source_sha256, batch.operations)
    else:
        data["note"] = "Aucune opération n'est appliquée : corrigez l'opération en erreur et recommencez."
    return data


def _require_ok(batch: Batch, loaded: Loaded | None = None) -> None:
    if not batch.ok:
        raise ToolError("invalid_operations", "Les opérations échouent ; rien n'a été modifié.",
                        plan_data(loaded, batch))


def _working(access: Access, source: str, operations: list | None) -> tuple[Loaded, Document, Batch | None]:
    """The project, with unsaved operations applied to a copy when some are given."""
    loaded = load_project(access, source)
    if not operations:
        return loaded, loaded.document, None
    batch = run_batch(access, loaded.document, loaded.sha256, operations)
    _require_ok(batch, loaded)
    return loaded, batch.document, batch


def _auto_output(access: Access, source: Path) -> Path:
    """``<name>-v2.manta`` (then -v3...) next to the source: the first name not taken."""
    base = re.sub(r"-v\d+$", "", source.stem)
    for number in range(2, 10_000):
        candidate = source.with_name(f"{base}-v{number}{PROJECT_SUFFIX}")
        if not candidate.exists():
            return access.write_target(str(candidate), (PROJECT_SUFFIX,), "projet de sortie")
    raise ToolError("conflict", "Aucun nom de version libre.")


# --- Read tools -----------------------------------------------------------------------------


class InfoParams(_Params):
    pass


def tool_info(access: Access, params: InfoParams) -> dict:
    return {
        "name": "Manta Layers assistant interface", "version": __version__, "contract": CONTRACT_VERSION,
        "read_only": access.read_only,
        "folders": {"read": [str(path) for path in access.inputs], "write": [str(path) for path in access.outputs]},
        "tools": [tool.name for tool in TOOLS],
        "operations": OPERATION_NAMES,
        "formats": {"import": ["PNG", "JPEG", "WebP", "BMP", "GIF (animated)", "APNG (animated)"],
                    "export": ["PNG", "JPEG", "WebP", "GIF (animated)", "APNG (animated)"],
                    "project": ".manta (format 2, or 3 with folders and shapes)"},
        "limits": {
            "operations_per_batch": limits.MAX_OPERATIONS, "new_layers_per_batch": limits.MAX_NEW_LAYERS,
            "images_per_batch": limits.MAX_BATCH_IMAGES, "layers_per_project": MAX_LAYERS,
            "canvas_side": MAX_DIMENSION, "canvas_pixels": MAX_DOCUMENT_PIXELS,
            "export_pixels": limits.MAX_EXPORT_PIXELS, "variants": limits.MAX_VARIANTS,
            "composed_animation_frames": limits.MAX_COMPOSED_FRAMES,
            "preview_side": limits.MAX_PREVIEW_SIDE, "page_size": limits.MAX_PAGE,
        },
        "rules": [
            "Original projects are never modified: changes are written to a new .manta file.",
            "Writing tools describe what they would do until confirm=true; confirm=true is not proof that a human agreed.",
            "Layers are designated by id (names are not unique); use '@ref' for layers created earlier in a batch.",
            "Missing fonts are never installed: text uses a substitute and a warning says which.",
        ],
        "not_supported": ["AI image generation", "AI background removal (model not bundled)",
                          "keyframe animation (animated layers play their own frames)", "network access"],
    }


class InspectParams(_Params):
    source: ReadPath


def tool_inspect_project(access: Access, params: InspectParams) -> dict:
    return project_info(load_project(access, params.source))


class ListLayersParams(_Params):
    source: ReadPath
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=limits.MAX_PAGE)] = limits.DEFAULT_PAGE
    kind: Literal["image", "text", "shape"] | None = None
    folder: LayerRef | None = Field(None, description="Only the layers of this folder id.")
    name_contains: Annotated[str, StringConstraints(max_length=200)] | None = None


def tool_list_layers(access: Access, params: ListLayersParams) -> dict:
    loaded = load_project(access, params.source)
    document = loaded.document
    rows = [(z, layer) for z, layer in enumerate(document.layers)
            if (params.kind is None or layer.kind == params.kind)
            and (params.folder is None or layer.folder == params.folder)
            and (not params.name_contains or params.name_contains.casefold() in layer.name.casefold())]
    page = rows[params.offset:params.offset + params.limit]
    measurer = Measurer(document)
    end = params.offset + len(page)
    return {"total": len(rows), "offset": params.offset, "count": len(page),
            "next_offset": end if end < len(rows) else None, "order": "z grows towards the top of the stack",
            "canvas": {"width": document.width, "height": document.height},
            "layers": [layer_row(measurer, layer, z) for z, layer in page]}


class GetLayerParams(_Params):
    source: ReadPath
    layers: Annotated[list[LayerRef], Field(min_length=1, max_length=20)]


def tool_get_layer(access: Access, params: GetLayerParams) -> dict:
    document = load_project(access, params.source).document
    measurer = Measurer(document)
    found = []
    for identifier in params.layers:
        layer = document.layer(identifier)
        if layer is None:
            raise ToolError("not_found", f"Calque introuvable : {identifier}")
        found.append(layer_detail(measurer, layer, document.layers.index(layer)))
    return {"layers": found}


def tool_validate_project(access: Access, params: InspectParams) -> dict:
    loaded = load_project(access, params.source)
    return {"path": str(loaded.path), "sha256": loaded.sha256,
            **validate_project(loaded, Measurer(loaded.document))}


class AnalyzeLayoutParams(_Params):
    source: ReadPath
    operations: OperationsList | None = None
    layers: Annotated[list[LayerRef], Field(min_length=1, max_length=limits.MAX_ANALYZED_LAYERS)] | None = Field(
        None, description="Layer ids to analyse (default: every visible layer).")
    groups: dict[Annotated[str, StringConstraints(min_length=1, max_length=60)],
                 Annotated[list[LayerRef], Field(min_length=1, max_length=limits.MAX_ANALYZED_LAYERS)]] | None = Field(
        None, description="Named groups of layer ids; only overlaps between different groups are reported.")
    min_margin: Annotated[float, Field(ge=0, le=MAX_DIMENSION)] | None = Field(
        None, description="Report layers closer than this (px) to a canvas edge.")


def tool_analyze_layout(access: Access, params: AnalyzeLayoutParams) -> dict:
    loaded, document, batch = _working(access, params.source, params.operations)
    measurer = Measurer(document)

    def resolve(value: str) -> Layer:
        return batch.ctx.layer(value) if batch else _find(document, value)
    if params.layers:
        chosen = [resolve(value) for value in params.layers]
    else:
        chosen = [layer for layer in document.layers if document.is_visible(layer)]
    if len(chosen) > limits.MAX_ANALYZED_LAYERS:
        raise ToolError("limit_exceeded", f"Trop de calques à comparer ({len(chosen)} > {limits.MAX_ANALYZED_LAYERS}) : "
                        "donnez layers ou groups.")
    boxes = {layer.id: measurer.bounds(layer) for layer in chosen}
    canvas = Box(0, 0, document.width, document.height)
    outside, margins = [], []
    for layer in chosen:
        box = boxes[layer.id]
        overflow = {"left": max(0.0, -box.x), "top": max(0.0, -box.y), "right": max(0.0, box.right - canvas.w),
                    "bottom": max(0.0, box.bottom - canvas.h)}
        if any(overflow.values()):
            outside.append({"id": layer.id, "name": layer.name, "bounds": box.to_dict(),
                            "status": "outside" if canvas.intersection(box) is None else "partly_outside",
                            "overflow": {side: round(amount, 2) for side, amount in overflow.items() if amount}})
        gaps = {"left": box.x, "top": box.y, "right": canvas.w - box.right, "bottom": canvas.h - box.bottom}
        if params.min_margin is not None and min(gaps.values()) < params.min_margin:
            margins.append({"id": layer.id, "name": layer.name,
                            "margins": {side: round(value, 2) for side, value in gaps.items()}})
    membership: dict[str, str] = {}
    if params.groups:
        for name, members in params.groups.items():
            for value in members:
                membership.setdefault(resolve(value).id, name)
    overlaps = []
    for index, first in enumerate(chosen):
        for second in chosen[index + 1:]:
            if params.groups and (first.id not in membership or second.id not in membership
                                  or membership[first.id] == membership[second.id]):
                continue
            common = boxes[first.id].intersection(boxes[second.id])
            if common is None:
                continue
            smaller = min(boxes[first.id].w * boxes[first.id].h, boxes[second.id].w * boxes[second.id].h)
            overlaps.append({"a": first.id, "b": second.id, "names": [first.name, second.name],
                             **({"groups": [membership[first.id], membership[second.id]]} if params.groups else {}),
                             "intersection": common.to_dict(), "area": round(common.w * common.h, 1),
                             "fraction_of_smaller": round(common.w * common.h / smaller, 3) if smaller else 0})
    overlaps.sort(key=lambda item: -item["area"])
    return {"canvas": {"width": document.width, "height": document.height}, "analyzed": len(chosen),
            "bounds": {layer.id: boxes[layer.id].to_dict() for layer in chosen[:limits.MAX_PAGE]},
            "outside_canvas": outside, "margin_violations": margins,
            "overlaps": overlaps[:200], "overlaps_total": len(overlaps),
            "note": "An overlap is information, not an error: backgrounds, frames and captions overlap on purpose."}


def _find(document: Document, identifier: str) -> Layer:
    layer = document.layer(identifier)
    if layer is None:
        raise ToolError("not_found", f"Calque introuvable : {identifier}")
    return layer


class MeasureTextParams(_Params):
    text: Annotated[str, StringConstraints(min_length=1, max_length=limits.MAX_TEXT_CHARS)]
    font_family: Annotated[str, StringConstraints(min_length=1, max_length=200)] = "Arial"
    font_size: Annotated[int, Field(ge=8, le=300)] = 56
    character_spacing: Annotated[float, Field(ge=-50, le=200)] = 0
    deformation: Literal["straight", "arc", "u", "u_inverted", "custom"] = "straight"
    curve_intensity: Annotated[float, Field(ge=-100, le=100)] = 0
    rotation: Annotated[float, Field(ge=-3600, le=3600)] = 0


def tool_measure_text(access: Access, params: MeasureTextParams) -> dict:
    layer = Layer(kind="text", text=params.text, font_family=params.font_family, font_size=params.font_size,
                  character_spacing=params.character_spacing, text_deformation=params.deformation,
                  curve_intensity=params.curve_intensity, rotation=params.rotation)
    box = Measurer(Document(MAX_DIMENSION, MAX_DIMENSION)).bounds(layer)
    report = font_report(layer)
    return {"bounds_at_origin": box.to_dict(), "width": round(box.w, 2), "height": round(box.h, 2),
            "font": {"requested": params.font_family, "installed": report is None,
                     "used": report["used"] if report else params.font_family}}


class InspectAnimationParams(_Params):
    source: ReadPath
    layer: LayerRef | None = Field(None, description="One animated layer id (default: all).")


def tool_inspect_animation(access: Access, params: InspectAnimationParams) -> dict:
    loaded = load_project(access, params.source)
    document = loaded.document
    animated = [layer for layer in document.layers if layer.is_animated and (params.layer in (None, layer.id))]
    if params.layer and not animated:
        raise ToolError("not_found", f"Aucun calque animé avec cet identifiant : {params.layer}")
    rows = [{"id": layer.id, "name": layer.name, "frames": len(layer.frame_durations),
             "duration_ms": sum(layer.frame_durations),
             "frame_durations_ms": layer.frame_durations[:200], "truncated": len(layer.frame_durations) > 200,
             "visible": document.is_visible(layer)} for layer in animated]
    segments = export_segments(document) if document_duration(document) > 0 else []
    return {"animated_layers": rows, "document_duration_ms": document_duration(document), "loops": "forever",
            "export_frames": len(segments),
            "note": "Each animated layer plays its own frames from 0 ms and loops; the document lasts as long as the "
                    "longest one. There are no global keyframes."}


class DescribeOperationsParams(_Params):
    operation: str | None = Field(None, description="One operation name (default: all).")


def _short(schema: dict, defs: dict) -> str:
    if "$ref" in schema:
        return _short(defs[schema["$ref"].split("/")[-1]], defs)
    if "enum" in schema:
        values = schema["enum"]
        return "|".join(str(v) for v in values) if len(values) <= 12 else f"one of {len(values)} values"
    if "const" in schema:
        return str(schema["const"])
    if "anyOf" in schema:
        parts = [_short(item, defs) for item in schema["anyOf"]]
        return "|".join(dict.fromkeys(parts))
    kind = schema.get("type", "object")
    if kind == "array":
        return f"[{_short(schema.get('items', {}), defs)}]"
    if kind == "string" and "pattern" in schema and "9a-fA-F" in schema["pattern"]:
        return "#RRGGBB"
    if kind == "object" and "properties" in schema:
        return "{" + ", ".join(f"{k}: {_short(v, defs)}" for k, v in schema["properties"].items()) + "}"
    low, high = schema.get("minimum", schema.get("exclusiveMinimum")), schema.get("maximum")
    bounds = f" {low}..{high}" if low is not None or high is not None else ""
    return f"{kind}{bounds}"


def tool_describe_operations(access: Access, params: DescribeOperationsParams) -> dict:
    schema = OPERATIONS.json_schema()
    defs = schema.get("$defs", {})
    catalogue = {}
    for definition in defs.values():
        op = definition.get("properties", {}).get("op", {}).get("const")
        if not op or (params.operation and op != params.operation):
            continue
        required = set(definition.get("required", []))
        fields = {}
        for field_name, field_schema in definition.get("properties", {}).items():
            if field_name == "op":
                continue
            text = _short(field_schema, defs)
            if field_name not in required and "default" in field_schema:
                text += f" = {json.dumps(field_schema['default'])}"
            fields[field_name + ("" if field_name in required else "?")] = text
        catalogue[op] = {"about": " ".join(definition.get("description", "").split()), "fields": fields}
    if params.operation and not catalogue:
        raise ToolError("not_found", f"Opération inconnue : {params.operation}. Connues : {', '.join(OPERATION_NAMES)}")
    return {
        "conventions": {
            "coordinates": "document pixels, origin top-left, x to the right, y downwards",
            "layer_position": "x,y of a layer = its top-left corner before rotation (also the rotation pivot)",
            "rotation": "degrees, clockwise",
            "visual_bounds": "axis-aligned box of the layer after scale and rotation; add/move/align/place use it",
            "anchors": list(ANCHORS),
            "refs": "'ref' on a creating operation, '@ref' in later operations of the same batch",
            "fields": "'name?' = optional, '= v' = default",
            "colors": "#RRGGBB (no alpha: use opacity on the layer)",
        },
        "operations": catalogue,
    }


# --- Plan, preview and render ---------------------------------------------------------------


class PlanParams(_Params):
    source: ReadPath
    operations: OperationsList


def tool_plan_changes(access: Access, params: PlanParams) -> dict:
    loaded = load_project(access, params.source)
    batch = run_batch(access, loaded.document, loaded.sha256, params.operations)
    data = plan_data(loaded, batch)
    if batch.ok:
        data["next"] = ("Show this plan (and a preview: mantalayers_render_preview with the same operations) to the "
                        "user. After their agreement call mantalayers_apply_changes with expected_source_sha256, "
                        "plan_sha256 and confirm=true.")
    return data


class _Render(_Params):
    source: ReadPath
    operations: OperationsList | None = Field(
        None, description="Unsaved operations to preview on a copy (nothing is written).")
    max_side: Side = limits.DEFAULT_PREVIEW_SIDE
    matte: Matte = Field("checker", description="What shows through transparent pixels in the returned image.")
    time_ms: Annotated[float, Field(ge=0, le=600_000)] = Field(0, description="Instant of animated layers.")


def _image_result(image, data: dict, matte: str) -> ToolResult:
    png, size = inline_png(image, matte)
    return ToolResult({**data, "image": {"mime": "image/png", "width": size[0], "height": size[1], "bytes": len(png)}},
                      [("image/png", png)])


def _canvas(document: Document) -> dict:
    return {"width": document.width, "height": document.height, "background": document.background or "transparent"}


def tool_render_preview(access: Access, params: _Render) -> ToolResult:
    loaded, document, batch = _working(access, params.source, params.operations)
    check_canvas(document)
    image = render_reduced(document, params.max_side, params.time_ms)
    return _image_result(image, {"canvas": _canvas(document), "scale": round(image.width / document.width, 4),
                                 "source_sha256": loaded.sha256, "operations_applied": len(params.operations or [])},
                         params.matte)


class RenderLayerParams(_Render):
    layer: LayerRef
    crop: bool = Field(True, description="true: only the layer's visible pixels; false: canvas-sized.")


def tool_render_layer(access: Access, params: RenderLayerParams) -> ToolResult:
    loaded, document, batch = _working(access, params.source, params.operations)
    identifier = batch.ctx.layer(params.layer).id if batch else _find(document, params.layer).id
    image, origin = render_layer(document, identifier, params.crop)
    if max(image.size) > params.max_side:
        scale = params.max_side / max(image.size)
        from PIL import Image
        image = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))),
                             Image.Resampling.LANCZOS)
    data = {"layer": identifier, "canvas": _canvas(document)}
    if origin is not None:
        data["origin"] = {"x": origin[0], "y": origin[1]}
    return _image_result(image, data, params.matte)


class RenderRegionParams(_Render):
    x: float
    y: float
    width: Annotated[float, Field(gt=0)]
    height: Annotated[float, Field(gt=0)]


def tool_render_region(access: Access, params: RenderRegionParams) -> ToolResult:
    loaded, document, batch = _working(access, params.source, params.operations)
    image = render_box(document, Box(params.x, params.y, params.width, params.height), params.max_side,
                       params.time_ms)
    return _image_result(image, {"region": {"x": params.x, "y": params.y, "width": params.width,
                                            "height": params.height}, "canvas": _canvas(document)}, params.matte)


# --- Writing tools --------------------------------------------------------------------------


def _write_reply(confirm: bool, would: dict, written: Callable[[], dict]) -> dict:
    if not confirm:
        return {"applied": False, "dry_run": True, **would,
                "note": "Rien n'est écrit : rappelez l'outil avec confirm=true après accord de l'utilisateur."}
    return {"applied": True, **written()}


class ApplyParams(_Params):
    source: ReadPath
    operations: OperationsList
    expected_source_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] = Field(
        description="sha256 of the source given by mantalayers_plan_changes: refused if the file changed since.")
    plan_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None = Field(
        None, description="plan_sha256 of the plan the user saw: refused if the operations differ.")
    output: WritePath | None = Field(None, description="New .manta file (default: <name>-v2.manta next to the source).")
    confirm: Confirm = False


def tool_apply_changes(access: Access, params: ApplyParams) -> dict:
    loaded = load_project(access, params.source)
    if loaded.sha256 != params.expected_source_sha256:
        raise ToolError("conflict", "Le projet a changé depuis la préparation du plan : refaites mantalayers_plan_changes.",
                        {"expected": params.expected_source_sha256, "current": loaded.sha256})
    batch = run_batch(access, loaded.document, loaded.sha256, params.operations)
    _require_ok(batch, loaded)
    plan = plan_data(loaded, batch)
    if params.plan_sha256 and params.plan_sha256 != plan["plan_sha256"]:
        raise ToolError("conflict", "Les opérations ne sont pas celles du plan présenté : refaites le plan.",
                        {"expected": params.plan_sha256, "current": plan["plan_sha256"]})
    target = (access.write_target(params.output, (PROJECT_SUFFIX,), "projet de sortie") if params.output
              else _auto_output(access, loaded.path))
    return _write_reply(params.confirm, {"output": str(target), "plan": plan},
                        lambda: {"output": save_new_project(batch.document, target), "plan": plan})


class CreateParams(_Params):
    output: WritePath
    width: Annotated[int, Field(ge=1, le=MAX_DIMENSION)] = 1280
    height: Annotated[int, Field(ge=1, le=MAX_DIMENSION)] = 720
    background: Hex | Literal["transparent", "white", "black"] = "transparent"
    template: ReadPath | None = Field(None, description="A .manta project used as the starting point (copied).")
    operations: OperationsList = []
    confirm: Confirm = False

    @model_validator(mode="after")
    def _template(self):
        if self.template and {"width", "height", "background"} & self.model_fields_set:
            raise ValueError("template : width, height et background viennent du modèle")
        return self


def tool_create_project(access: Access, params: CreateParams) -> dict:
    target = access.write_target(params.output, (PROJECT_SUFFIX,), "projet de sortie")
    if params.template:
        loaded = load_project(access, params.template)
        document, source_sha, label = loaded.document, loaded.sha256, None
    else:
        if params.width * params.height > MAX_DOCUMENT_PIXELS:
            raise ToolError("limit_exceeded", "Canevas trop grand : 120 millions de pixels au plus.")
        document, loaded = Document(params.width, params.height, background_value(params.background)), None
        label = "new document"
        source_sha = hashlib.sha256(_canonical(params.model_dump(mode="json", exclude={"confirm"})).encode()).hexdigest()
    batch = run_batch(access, document, source_sha, params.operations)
    _require_ok(batch, loaded)
    plan = plan_data(loaded, batch, label)
    return _write_reply(params.confirm, {"output": str(target), "plan": plan},
                        lambda: {"output": save_new_project(batch.document, target), "plan": plan})


class SavePreviewParams(_Render):
    output: WritePath
    layer: LayerRef | None = None
    region: dict[Literal["x", "y", "width", "height"], float] | None = None
    confirm: Confirm = False

    @model_validator(mode="after")
    def _one(self):
        if self.layer and self.region:
            raise ValueError("layer et region s'excluent")
        if self.region is not None and set(self.region) != {"x", "y", "width", "height"}:
            raise ValueError("region : x, y, width et height sont requis")
        return self


def tool_save_preview(access: Access, params: SavePreviewParams) -> dict:
    target = access.write_target(params.output, (".png",), "aperçu")
    loaded, document, batch = _working(access, params.source, params.operations)
    if params.layer:
        image, _origin = render_layer(document, batch.ctx.layer(params.layer).id if batch
                                      else _find(document, params.layer).id, True)
    elif params.region:
        image = render_box(document, Box(**params.region), params.max_side, params.time_ms)
    else:
        image = render_reduced(document, params.max_side, params.time_ms)
    image = with_matte(image, params.matte)
    return _write_reply(params.confirm, {"output": str(target), "width": image.width, "height": image.height},
                        lambda: {"file": write_still(image, target)})


ExportFormat = Literal["png", "jpeg", "webp", "gif", "apng"]
_FORMAT_SUFFIXES = {"png": (".png",), "jpeg": (".jpg", ".jpeg"), "webp": (".webp",), "gif": (".gif",), "apng": (".png",)}


class ExportProjectParams(_Params):
    source: ReadPath
    operations: OperationsList | None = None
    output: WritePath
    format: ExportFormat | None = Field(None, description="Default: from the extension. apng needs a .png name.")
    time_ms: Annotated[float, Field(ge=0, le=600_000)] = 0
    confirm: Confirm = False


def tool_export_project(access: Access, params: ExportProjectParams) -> dict:
    suffix = Path(params.output).suffix.lower()
    fmt = params.format or {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp", ".gif": "gif"}.get(suffix)
    if fmt is None or suffix not in _FORMAT_SUFFIXES[fmt]:
        raise invalid(f"Format et extension incompatibles : {params.format or 'déduit'} / {suffix or 'aucune'}.")
    target = access.write_target(params.output, _FORMAT_SUFFIXES[fmt], "fichier d'export")
    loaded, document, batch = _working(access, params.source, params.operations)
    check_canvas(document)
    animated = fmt in ("gif", "apng")
    if animated and document_duration(document) <= 0:
        raise invalid("Le document ne contient aucun calque animé : exportez-le en PNG, JPEG ou WebP.")
    would = {"output": str(target), "format": fmt, "width": document.width, "height": document.height}
    if animated:
        would["frames"] = len(export_segments(document, quantum=10 if fmt == "gif" else 1))

    def write() -> dict:
        if animated:
            return {"file": write_animation(document, target, "GIF" if fmt == "gif" else "APNG")}
        return {"file": write_still(render_full(document, params.time_ms), target)}
    return _write_reply(params.confirm, would, write)


class ExportLayersParams(_Params):
    source: ReadPath
    layers: Annotated[list[LayerRef], Field(min_length=1, max_length=limits.MAX_EXPORT_LAYERS)]
    operations: OperationsList | None = None
    output_dir: WriteDir
    format: Literal["png", "webp"] = "png"
    crop: bool = Field(True, description="true: only the visible pixels of each layer; false: canvas-sized.")
    confirm: Confirm = False


def tool_export_layers(access: Access, params: ExportLayersParams) -> dict:
    folder = access.write_folder(params.output_dir)
    loaded, document, batch = _working(access, params.source, params.operations)
    resolve = (lambda value: batch.ctx.layer(value)) if batch else (lambda value: _find(document, value))
    chosen = [resolve(value) for value in params.layers]
    if len({layer.id for layer in chosen}) != len(chosen):
        raise invalid("Un même calque est cité plusieurs fois.")
    targets = [access.write_target(str(folder / f"{safe_file_stem(layer.name, 'Calque')[:60]}-{layer.id[:8]}.{params.format}"),
                                   (f".{params.format}",), "export de calque") for layer in chosen]

    def write() -> dict:
        files = []
        for layer, target in zip(chosen, targets):
            image, origin = render_layer(document, layer.id, params.crop)
            info = write_still(image, target)
            files.append({"layer": layer.id, "name": layer.name, **info,
                          **({"origin": {"x": origin[0], "y": origin[1]}} if origin else {})})
        return {"files": files}
    return _write_reply(params.confirm, {"files": [str(target) for target in targets]}, write)


class Variant(_Params):
    name: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.\- ]{1,60}$")]
    operations: OperationsList


class VariantsParams(_Params):
    source: ReadPath
    variants: Annotated[list[Variant], Field(min_length=1, max_length=limits.MAX_VARIANTS)]
    output_dir: WriteDir
    export_png: bool = Field(False, description="Also write a PNG of each variant.")
    confirm: Confirm = False


def tool_generate_variants(access: Access, params: VariantsParams) -> dict:
    if len({variant.name.casefold() for variant in params.variants}) != len(params.variants):
        raise invalid("Les noms de variantes doivent être différents.")
    folder = access.write_folder(params.output_dir)
    loaded = load_project(access, params.source)
    stem = safe_file_stem(loaded.path.stem, "projet")
    plans = []
    for variant in params.variants:
        batch = run_batch(access, loaded.document, loaded.sha256, variant.operations, seed_extra=variant.name)
        if not batch.ok:
            raise ToolError("invalid_operations", f"La variante « {variant.name} » échoue ; rien n'a été écrit.",
                            {"variant": variant.name, "plan": plan_data(loaded, batch)})
        base = f"{stem}-{safe_file_stem(variant.name, 'variante')}"
        manta = access.write_target(str(folder / f"{base}{PROJECT_SUFFIX}"), (PROJECT_SUFFIX,), "variante")
        png = access.write_target(str(folder / f"{base}.png"), (".png",), "export") if params.export_png else None
        plans.append((variant, batch, manta, png))
    would = {"variants": [{"name": variant.name, "project": str(manta), **({"png": str(png)} if png else {}),
                           "warnings": plan_data(loaded, batch)["warnings"]} for variant, batch, manta, png in plans]}

    def write() -> dict:
        done = []
        for variant, batch, manta, png in plans:
            entry = {"name": variant.name, "project": save_new_project(batch.document, manta)}
            if png:
                entry["png"] = write_still(render_full(batch.document), png)
            done.append(entry)
        return {"variants": done}
    return _write_reply(params.confirm, would, write)


def _tool(name: str, description: str, params: type[BaseModel], permission: str, handler: Callable) -> Tool:
    return Tool(name, description, params, permission, handler)  # type: ignore[arg-type]


TOOLS: list[Tool] = [
    _tool("mantalayers_info", "Version, allowed folders, limits, operations and rules of the Manta Layers interface. "
          "Call it first.", InfoParams, "read", tool_info),
    _tool("mantalayers_describe_operations", "Compact catalogue of the editing operations (parameters, defaults) "
          "and the coordinate conventions. Needed to write operations for plan/apply/preview.",
          DescribeOperationsParams, "read", tool_describe_operations),
    _tool("mantalayers_inspect_project", "Metadata of a .manta project: canvas, background, layer and folder counts, "
          "animation, template roles, file fingerprint.", InspectParams, "read", tool_inspect_project),
    _tool("mantalayers_list_layers", "Paginated layers with id, kind, state and visual bounds (z = 0 is the bottom).",
          ListLayersParams, "read", tool_list_layers),
    _tool("mantalayers_get_layer", "Full properties of up to 20 layers by id: transform, text, shape, image, "
          "animation, edits.", GetLayerParams, "read", tool_get_layer),
    _tool("mantalayers_validate_project", "Integrity check: unreadable images, missing resources and fonts, layers "
          "outside the canvas, duplicate names.", InspectParams, "read", tool_validate_project),
    _tool("mantalayers_analyze_layout", "Layers outside the canvas, margins and overlaps between layers or groups "
          "(operations may be previewed unsaved).", AnalyzeLayoutParams, "read", tool_analyze_layout),
    _tool("mantalayers_measure_text", "Visual size of a text with a font, size and shape, before adding it.",
          MeasureTextParams, "read", tool_measure_text),
    _tool("mantalayers_inspect_animation", "Animated layers: frame counts and durations, document duration, "
          "number of frames an export would hold.", InspectAnimationParams, "read", tool_inspect_animation),
    _tool("mantalayers_plan_changes", "Simulate a batch of operations on a copy: per-operation result, created layer "
          "ids and bounds, warnings, plan_sha256. Writes nothing.", PlanParams, "read", tool_plan_changes),
    _tool("mantalayers_render_preview", "Image of the whole document (or of unsaved operations) from the editor's own "
          "renderer, reduced to max_side.", _Render, "read", tool_render_preview),
    _tool("mantalayers_render_layer", "Image of one layer alone with its transformations (hidden layers too).",
          RenderLayerParams, "read", tool_render_layer),
    _tool("mantalayers_render_region", "Image of a rectangle of the canvas, in document pixels.",
          RenderRegionParams, "read", tool_render_region),
    _tool("mantalayers_apply_changes", "Apply a planned batch and write it as a NEW .manta file (the source is never "
          "modified). Needs expected_source_sha256 and confirm=true, after the user agreed to the plan.",
          ApplyParams, "write", tool_apply_changes),
    _tool("mantalayers_create_project", "Create a new .manta project (size, background, optional template and "
          "operations). Needs confirm=true.", CreateParams, "write", tool_create_project),
    _tool("mantalayers_save_preview", "Write a preview (document, layer or region) as a PNG in an allowed folder. "
          "Needs confirm=true.", SavePreviewParams, "write", tool_save_preview),
    _tool("mantalayers_export_project", "Export the document as PNG, JPEG, WebP, or animated GIF/APNG into a new file. "
          "Needs confirm=true.", ExportProjectParams, "write", tool_export_project),
    _tool("mantalayers_export_layers", "Export selected layers one by one as PNG or WebP files. Needs confirm=true.",
          ExportLayersParams, "write", tool_export_layers),
    _tool("mantalayers_generate_variants", "From one project, write up to 10 independent variants (each its own "
          "operations), optionally with a PNG each. Needs confirm=true.", VariantsParams, "write",
          tool_generate_variants),
]
TOOLS_BY_NAME = {tool.name: tool for tool in TOOLS}


def dispatch(access: Access, name: str, arguments: dict | None) -> ToolResult:
    """Validate and run one tool; the single entry point of the MCP server and of the command line."""
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        raise ToolError("invalid_input", f"Outil inconnu : {name}", {"tools": [item.name for item in TOOLS]})
    if tool.permission == "write" and access.read_only:
        raise ToolError("permission_denied", "Lecture seule : aucun dossier d'écriture n'est autorisé.")
    try:
        params = tool.params.model_validate(arguments or {})
    except ValidationError as error:
        problems = [{"at": ".".join(str(part) for part in item["loc"]) or "input", "problem": item["msg"]}
                    for item in error.errors()[:10]]
        raise ToolError("invalid_input", f"{name} : " + "; ".join(f"{p['at']}: {p['problem']}" for p in problems),
                        {"problems": problems}) from None
    result = tool.handler(access, params)
    result = result if isinstance(result, ToolResult) else ToolResult(result)
    size = len(json.dumps(result.data, ensure_ascii=False, separators=(",", ":"), default=str))
    if size > limits.MAX_RESPONSE_CHARS:
        raise ToolError("limit_exceeded", f"Réponse trop volumineuse ({size} caractères) : utilisez offset/limit, "
                        "layers ou groups pour réduire le résultat.")
    return result

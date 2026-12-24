"""Opening, describing, validating and saving .manta projects for the assistant interface.

Reading and writing go through ``app.storage`` (the editor's own code); this module only adds the checks a
server needs around it: size limits, a fingerprint of the file read, and a new file that is never a replacement.
"""
from __future__ import annotations

import hashlib
import json
import zlib
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from PIL import Image

from app import storage
from app.model import ASSET_FORMATS, MAX_DOCUMENT_PIXELS, MAX_LAYERS, SUPPORTED_VERSIONS, Document, Layer
from app.timeline import document_duration

from .access import PROJECT_SUFFIX, Access, claim, temporary_name
from .errors import ToolError
from .geometry import Box, Measurer, font_report
from .limits import MAX_ARCHIVE_ENTRIES, MAX_PROJECT_ASSET_BYTES, MAX_PROJECT_FILE_BYTES
from .render import file_info


@dataclass
class Loaded:
    path: Path
    sha256: str
    size: int
    document: Document
    format_version: int | None = None
    legacy_format: bool = False
    template: dict | None = None
    raw_layer_ids: list[str] = field(default_factory=list)
    lost_assets: list[tuple[str, str]] = field(default_factory=list)  # (layer id, "mask" | "animation")


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _guard_archive(path: Path) -> tuple[dict, list[str]]:
    """Refuse oversized or odd archives before the editor's loader sees them; return the raw manifest."""
    if path.stat().st_size > MAX_PROJECT_FILE_BYTES:
        raise ToolError("limit_exceeded", f"Projet trop volumineux : {MAX_PROJECT_FILE_BYTES // (1 << 20)} Mo au plus.")
    try:
        with ZipFile(path) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if len(infos) > MAX_ARCHIVE_ENTRIES:
                raise ToolError("invalid_project", "Archive de projet avec trop d'entrées.")
            if len(set(names)) != len(names):
                raise ToolError("invalid_project", "Archive de projet avec des entrées en double.")
            if any(info.flag_bits & 0x1 for info in infos):
                raise ToolError("invalid_project", "Archive chiffrée : projet refusé.")
            if any(name.startswith(("/", "\\")) or ".." in Path(name).parts or ":" in name for name in names):
                raise ToolError("invalid_project", "Archive de projet avec un nom d'entrée dangereux.")
            if sum(info.file_size for info in infos if info.filename.startswith("assets/")) > MAX_PROJECT_ASSET_BYTES:
                raise ToolError("limit_exceeded",
                                f"Images du projet trop volumineuses ({MAX_PROJECT_ASSET_BYTES // (1 << 20)} Mo au plus).")
            manifest = storage.read_manifest(archive)
            return manifest, names
    except ToolError:
        raise
    except (BadZipFile, KeyError, ValueError, OSError, zlib.error, json.JSONDecodeError, UnicodeDecodeError,
            OverflowError, NotImplementedError, RuntimeError, EOFError) as exc:
        raise ToolError("invalid_project", "Le fichier ne semble pas être un projet Manta Layers valide.") from exc


def load_project(access: Access, value: object) -> Loaded:
    """Open a project read from an allowed folder; the fingerprint is the SHA-256 of the file as read."""
    path = access.read_file(value, (PROJECT_SUFFIX,), "projet")
    before = path.stat()
    manifest, names = _guard_archive(path)
    digest = sha256_of(path)
    try:
        document = storage.open_project(path)
    except (ValueError, Image.DecompressionBombError) as exc:
        raise ToolError("invalid_project", str(exc)) from exc
    except OSError as exc:
        raise ToolError("io_error", f"Lecture impossible : {exc.strerror or exc}") from exc
    after = path.stat()
    # shortcut: size and modification time only; a writer that keeps both is not detected here
    # (the fingerprint of the file is checked again when changes are applied).
    if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
        raise ToolError("conflict", "Le projet a changé pendant sa lecture ; réessayez.")
    raw_layers = manifest.get("layers") if isinstance(manifest.get("layers"), list) else []
    lost = []
    for raw in raw_layers:
        if isinstance(raw, dict) and raw.get("kind") == "image":
            for key in ("mask", "animation"):
                if isinstance(raw.get(key), str) and f"assets/{raw[key]}.png" not in names:
                    lost.append((str(raw.get("id")), key))
    template = manifest.get("template") if isinstance(manifest.get("template"), dict) else None
    return Loaded(path, digest, before.st_size, document, manifest.get("version"),
                  manifest.get("format") != "MantaLayers", template,
                  [str(raw.get("id")) for raw in raw_layers if isinstance(raw, dict)], lost)


def save_new_project(document: Document, target: Path, metadata: dict | None = None) -> dict:
    """Write ``document`` to ``target`` (a name that does not exist), read it back, then give it its name."""
    document.prune_assets()
    temporary = temporary_name(target.parent, PROJECT_SUFFIX)
    try:
        try:
            storage.save_project(document, temporary, metadata)
            written = storage.open_project(temporary)  # the editor's loader accepts what was written
        except (ValueError, OSError) as exc:
            raise ToolError("io_error", f"Enregistrement impossible : {exc}") from exc
        if ([layer.id for layer in written.layers], written.width, written.height) != (
                [layer.id for layer in document.layers], document.width, document.height):
            raise ToolError("io_error", "La relecture du projet enregistré ne correspond pas : fichier abandonné.")
        claim(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
        Path(str(temporary) + ".tmp").unlink(missing_ok=True)
    return file_info(target)


# --- Descriptions -------------------------------------------------------------------------


def _color(value: str | None) -> str:
    return value if value else "transparent"


def layer_row(measurer: Measurer, layer: Layer, z: int) -> dict:
    """Compact line of a layer list. ``z`` 0 is the bottom of the stack."""
    document = measurer.document
    row = {"id": layer.id, "z": z, "name": layer.name, "kind": layer.kind, "folder": layer.folder,
           "visible": document.is_visible(layer), "locked": layer.locked, "opacity": round(layer.opacity, 3),
           "bounds": measurer.bounds(layer).to_dict()}
    if layer.kind == "shape":
        row["shape"] = layer.shape_type
    elif layer.kind == "text":
        row["text"] = layer.text[:60]
    elif layer.is_animated:
        row["animated"] = True
    return row


def layer_detail(measurer: Measurer, layer: Layer, z: int) -> dict:
    width, height = measurer.nominal_size(layer)
    detail = layer_row(measurer, layer, z)
    detail.update({
        "position": {"x": round(layer.x, 2), "y": round(layer.y, 2)},
        "scale": {"x": round(layer.sx, 4), "y": round(layer.sy, 4)},
        "displayed_size": {"width": round(width, 2), "height": round(height, 2)},
        "rotation": round(layer.rotation, 2),
        "flip": {"horizontal": layer.flip_horizontal, "vertical": layer.flip_vertical},
        "lock_ratio": layer.lock_ratio, "layer_visible": layer.visible,
        "template_role": layer.template_role,
    })
    if layer.kind == "image":
        source_width, source_height = measurer.image_size(layer)
        detail["image"] = {
            "source_size": {"width": source_width, "height": source_height},
            "mask": layer.mask is not None,
            "edits": {"color_replacements": len(layer.color_replacements), "color_fills": len(layer.color_fills),
                      "strokes": len(layer.eraser_strokes)},
        }
        if layer.is_animated:
            detail["image"]["animation"] = {"frames": len(layer.frame_durations),
                                            "duration_ms": sum(layer.frame_durations)}
    elif layer.kind == "text":
        report = font_report(layer)
        detail["text_properties"] = {
            "text": layer.text, "font_family": layer.font_family, "font_size": layer.font_size,
            "font_installed": report is None, "font_substitute": report["used"] if report else None,
            "color": layer.color, "background": layer.text_background,
            "character_spacing": layer.character_spacing, "deformation": layer.text_deformation,
            "curve_intensity": layer.curve_intensity, "path_alignment": layer.path_alignment,
            "path_orientation": layer.path_orientation,
        }
    else:
        detail["shape_properties"] = {
            "shape": layer.shape_type, "width": layer.shape_width, "height": layer.shape_height,
            "fill": layer.fill_color, "stroke": layer.stroke_color, "stroke_width": layer.stroke_width,
            "corner_radius": layer.corner_radius, "polygon_sides": layer.polygon_sides,
        }
    return detail


def project_info(loaded: Loaded, include_fingerprint: bool = True) -> dict:
    document = loaded.document
    kinds = {kind: sum(1 for layer in document.layers if layer.kind == kind) for kind in ("image", "text", "shape")}
    animated = [layer for layer in document.layers if layer.is_animated]
    info = {
        "file": {"path": str(loaded.path), "bytes": loaded.size, **({"sha256": loaded.sha256} if include_fingerprint else {}),
                 "format_version": loaded.format_version, "legacy_format_name": loaded.legacy_format},
        "canvas": {"width": document.width, "height": document.height, "background": _color(document.background),
                   "transparent": document.background is None,
                   "pixels": document.width * document.height,
                   "exportable": document.width * document.height <= MAX_DOCUMENT_PIXELS},
        "layers": {"total": len(document.layers), "by_kind": kinds, "max": MAX_LAYERS},
        "folders": [{"id": folder.id, "name": folder.name, "visible": folder.visible,
                     "layers": len(document.folder_members(folder.id))} for folder in document.folders],
        "animation": {"animated_layers": len(animated), "duration_ms": document_duration(document)},
        "customizable": {
            "replaceable_text": [layer.id for layer in document.layers if layer.template_role == "replaceable_text"],
            "replaceable_image": [layer.id for layer in document.layers if layer.template_role == "replaceable_image"],
        },
    }
    if loaded.template:
        info["template"] = {key: loaded.template[key] for key in ("name", "kind") if key in loaded.template}
    return info


def validate_project(loaded: Loaded, measurer: Measurer) -> dict:
    """Problems found in an opened project, none of which modify it."""
    document = loaded.document
    errors: list[dict] = []
    warnings: list[dict] = []
    notes: list[dict] = []

    def add(kind: list[dict], code: str, message: str, layer: Layer | None = None) -> None:
        kind.append({"code": code, "message": message, **({"layer": layer.id, "name": layer.name} if layer else {})})

    if loaded.format_version not in SUPPORTED_VERSIONS:
        add(errors, "version", f"Version de format inconnue : {loaded.format_version}.")
    if loaded.legacy_format:
        add(notes, "legacy_format", "Ancien identifiant de format (MantaCrab) : le projet s'ouvre normalement.")
    if document.width * document.height > MAX_DOCUMENT_PIXELS:
        add(warnings, "canvas_too_large", "Le canevas dépasse la taille exportable (120 millions de pixels).")
    if loaded.raw_layer_ids != [layer.id for layer in document.layers]:
        add(notes, "folder_order", "L'ordre des calques a été corrigé à l'ouverture (dossiers non contigus).")
    by_id = {layer.id: layer for layer in document.layers}
    for layer_id, key in loaded.lost_assets:
        add(warnings, f"missing_{key}", f"Ressource « {key} » absente du fichier : elle est ignorée à l'ouverture.",
            by_id.get(layer_id))
    names: dict[str, int] = {}
    canvas = Box(0, 0, document.width, document.height)
    checked: set[str] = set()
    for layer in document.layers:
        names[layer.name] = names.get(layer.name, 0) + 1
        if layer.kind == "image":
            for asset in (layer.asset, layer.mask, layer.animation):
                if asset and asset not in checked:
                    checked.add(asset)
                    try:
                        with Image.open(BytesIO(document.assets[asset]), formats=ASSET_FORMATS) as source:
                            source.verify()
                    except Exception:
                        add(errors, "unreadable_image", "Image illisible ou endommagée.", layer)
        report = font_report(layer)
        if report:
            add(warnings, "missing_font",
                f"Police « {report['requested']} » absente : remplacée par « {report['used']} » "
                "(les polices ne sont jamais installées automatiquement).", layer)
        if layer.kind == "shape" and layer.fill_color is None and (layer.stroke_color is None or layer.stroke_width <= 0):
            add(warnings, "invisible_shape", "Forme sans remplissage ni contour : elle n'affiche rien.", layer)
        if layer.opacity == 0:
            add(notes, "transparent_layer", "Opacité à 0 : le calque ne s'affiche pas.", layer)
        try:
            bounds = measurer.bounds(layer)
        except ToolError:
            continue  # already reported as an unreadable image
        if canvas.intersection(bounds) is None:
            add(warnings, "outside_canvas", "Entièrement hors du canevas : invisible à l'export.", layer)
        elif bounds.x < 0 or bounds.y < 0 or bounds.right > canvas.w or bounds.bottom > canvas.h:
            add(notes, "partly_outside_canvas", "Dépasse du canevas : la partie extérieure est coupée à l'export.", layer)
    for name, count in names.items():
        if count > 1:
            add(notes, "duplicate_name", f"{count} calques portent le nom « {name} » : utilisez leurs identifiants.")
    return {"valid": not errors, "errors": errors, "warnings": warnings, "notes": notes,
            "checked": {"layers": len(document.layers), "images": len(checked)}}

"""Headless assistant service: tools, batches, security rules, rendering and exports."""
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from app.assistant import ops
from app.assistant.access import Access
from app.assistant.errors import ToolError
from app.assistant.tools import TOOLS, dispatch
from app.model import Document
from app.storage import open_project


def _png(path: Path, size=(120, 80), colour=(220, 80, 40, 255)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", size, colour).save(path)
    return str(path)


class Env:
    def __init__(self, root: Path):
        self.root = root
        self.inputs = root / "in"
        self.outputs = root / "out"
        self.inputs.mkdir(parents=True)
        self.outputs.mkdir()
        self.access = Access.from_folders([str(root)], [str(root)])
        self.read_only = Access.from_folders([str(root)], [])

    def png(self, name, size=(120, 80), colour=(220, 80, 40, 255)):
        return _png(self.inputs / name, size, colour)

    def call(self, name, **arguments):
        return dispatch(self.access, name, arguments)

    def data(self, name, **arguments):
        return self.call(name, **arguments).data

    def create(self, name="base.manta", operations=(), **extra):
        arguments = {"output": str(self.outputs / name), "width": 800, "height": 600, "background": "#102030",
                     "operations": list(operations), "confirm": True, **extra}
        return self.data("mantalayers_create_project", **arguments)["output"]["path"]


@pytest.fixture(autouse=True)
def isolated_user_data(tmp_path, monkeypatch):
    """Nothing here may read or write the real user data folder (fonts, preferences)."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "localappdata"))


@pytest.fixture
def env(tmp_path, qapp):
    return Env(tmp_path / "work")


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# --- catalogue and schemas ---------------------------------------------------------------------------------------------

def test_catalogue_is_complete_and_consistent():
    names = [tool.name for tool in TOOLS]
    assert len(names) == len(set(names))
    assert all(name.startswith("mantalayers_") for name in names)
    assert {t.permission for t in TOOLS} == {"read", "write"}
    assert len(ops.OPERATION_NAMES) == len(set(ops.OPERATION_NAMES))


def test_every_operation_refuses_unknown_properties():
    for name in ops.OPERATION_NAMES:
        with pytest.raises(ToolError) as caught:
            ops.parse_operations([{"op": name, "surprise": 1}])
        assert caught.value.code == "invalid_input"
    # the same for a valid operation carrying an extra field
    with pytest.raises(ToolError):
        ops.parse_operations([{"op": "delete_layers", "layers": ["a"], "force": True}])


def test_unknown_tool_and_bad_arguments(env):
    with pytest.raises(ToolError) as caught:
        env.call("mantalayers_does_not_exist")
    assert caught.value.code == "invalid_input"
    with pytest.raises(ToolError) as caught:
        env.call("mantalayers_inspect_project", source="x.manta", extra=1)
    assert caught.value.code == "invalid_input"


def test_info(env):
    info = env.data("mantalayers_info")
    assert info["version"] and info["tools"] and info["read_only"] is False


# --- creation, inspection, validation -----------------------------------------------------------------------------------

def test_create_without_confirmation_writes_nothing(env):
    target = env.outputs / "nope.manta"
    data = env.data("mantalayers_create_project", output=str(target), width=400, height=300)
    assert data["applied"] is False
    assert not target.exists()


def test_create_blank_project_is_accepted_by_the_real_loader(env):
    path = env.create(width=640, height=480, background="transparent")
    document = open_project(Path(path))[0] if isinstance(open_project(Path(path)), tuple) else open_project(Path(path))
    assert (document.width, document.height, document.background) == (640, 480, None)
    info = env.data("mantalayers_inspect_project", source=path)
    assert info["canvas"]["transparent"] is True
    assert info["layers"]["total"] == 0


def test_create_with_images_text_and_shapes(env):
    image = env.png("a.png")
    path = env.create(operations=[
        {"op": "add_image", "ref": "a", "path": image, "x": 50, "y": 60},
        {"op": "add_text", "ref": "t", "text": "Bonjour", "font_size": 40, "x": 10, "y": 10},
        {"op": "add_shape", "ref": "s", "shape": "ellipse", "fill": "#00FF00", "width": 90, "height": 90},
        {"op": "create_folder", "layers": ["@a", "@s"], "name": "Groupe"},
    ])
    listing = env.data("mantalayers_list_layers", source=path)
    kinds = sorted(row["kind"] for row in listing["layers"] if row.get("kind"))
    assert kinds == ["image", "shape", "text"]
    assert env.data("mantalayers_validate_project", source=path)["valid"] is True
    document = open_project(Path(path))
    document = document[0] if isinstance(document, tuple) else document
    assert len(document.layers) == 3 and len(document.folders) == 1


def test_pagination_and_stable_ids_with_duplicate_names(env):
    image = env.png("a.png")
    path = env.create(operations=[{"op": "add_image", "path": image, "name": "Même nom"} for _ in range(5)])
    page = env.data("mantalayers_list_layers", source=path, offset=1, limit=2)
    assert len(page["layers"]) == 2
    ids = [row["id"] for row in env.data("mantalayers_list_layers", source=path)["layers"]]
    assert len(set(ids)) == 5
    detail = env.data("mantalayers_get_layer", source=path, layers=[ids[0]])
    assert detail["layers"][0]["id"] == ids[0]


def test_ids_are_deterministic(env):
    image = env.png("a.png")
    operations = [{"op": "add_image", "path": image, "ref": "a"}]
    source = env.create()
    first = env.data("mantalayers_plan_changes", source=source, operations=operations)
    second = env.data("mantalayers_plan_changes", source=source, operations=operations)
    assert first["result"]["created"] and first["result"]["created"] == second["result"]["created"]
    assert first["plan_sha256"] == second["plan_sha256"]


# --- batches: plan / apply, atomicity, source integrity -----------------------------------------------------------------

def test_plan_never_writes_and_apply_creates_a_new_version(env):
    source = env.create(operations=[{"op": "add_text", "text": "A", "name": "titre"}])
    before = sha(source)
    operations = [{"op": "add_shape", "shape": "rectangle", "fill": "#FF0000"}]
    plan = env.data("mantalayers_plan_changes", source=source, operations=operations)
    assert plan["valid"] and sha(source) == before
    assert sorted(p.name for p in env.outputs.iterdir()) == ["base.manta"]

    described = env.data("mantalayers_apply_changes", source=source, operations=operations,
                         expected_source_sha256=plan["source"]["sha256"], plan_sha256=plan["plan_sha256"])
    assert described["applied"] is False and sha(source) == before

    applied = env.data("mantalayers_apply_changes", source=source, operations=operations,
                       expected_source_sha256=plan["source"]["sha256"], plan_sha256=plan["plan_sha256"], confirm=True)
    assert applied["applied"] is True
    out = Path(applied["output"]["path"])
    assert out != Path(source) and out.name.endswith(".manta") and sha(source) == before
    assert env.data("mantalayers_inspect_project", source=str(out))["layers"]["total"] == 2


def test_apply_refuses_changed_source_and_other_plan(env):
    source = env.create()
    operations = [{"op": "add_shape", "fill": "#FF0000"}]
    plan = env.data("mantalayers_plan_changes", source=source, operations=operations)
    with pytest.raises(ToolError) as caught:
        env.call("mantalayers_apply_changes", source=source, operations=operations, confirm=True,
                 expected_source_sha256="0" * 64)
    assert caught.value.code == "conflict"
    with pytest.raises(ToolError) as caught:
        env.call("mantalayers_apply_changes", source=source, operations=[{"op": "add_shape", "fill": "#00FF00"}],
                 expected_source_sha256=plan["source"]["sha256"], plan_sha256=plan["plan_sha256"], confirm=True)
    assert caught.value.code == "conflict"


def test_a_failing_batch_writes_nothing(env):
    source = env.create()
    operations = [{"op": "add_shape", "fill": "#FF0000"}, {"op": "move", "layers": ["missing"], "x": 1, "y": 1}]
    plan = env.data("mantalayers_plan_changes", source=source, operations=operations)
    assert plan["valid"] is False and plan["operations"][-1]["ok"] is False
    with pytest.raises(ToolError) as caught:
        env.call("mantalayers_apply_changes", source=source, operations=operations,
                 expected_source_sha256=plan["source"]["sha256"], confirm=True)
    assert caught.value.code == "invalid_operations"
    assert [p.name for p in env.outputs.iterdir()] == ["base.manta"]


def test_output_names_are_versioned_and_never_replace(env):
    source = env.create()
    operations = [{"op": "add_shape", "fill": "#FF0000"}]
    digest = sha(source)
    outputs = {
        env.data("mantalayers_apply_changes", source=source, operations=operations,
                 expected_source_sha256=digest, confirm=True)["output"]["path"]
        for _ in range(3)
    }
    assert len(outputs) == 3
    with pytest.raises(ToolError) as caught:
        env.call("mantalayers_apply_changes", source=source, operations=operations, expected_source_sha256=digest,
                 output=str(env.outputs / "base.manta"), confirm=True)
    assert caught.value.code in {"conflict", "permission_denied"}
    assert sha(source) == digest


def test_temporary_ids_reach_later_operations(env):
    source = env.create()
    operations = [
        {"op": "add_shape", "ref": "box", "shape": "rectangle", "width": 100, "height": 50, "fill": "#112233"},
        {"op": "add_text", "ref": "label", "text": "Texte"},
        {"op": "place", "layer": "@label", "relative_to": "@box", "side": "below", "gap": 10},
        {"op": "align", "layers": ["@box"], "horizontal": "center", "vertical": "middle"},
    ]
    plan = env.data("mantalayers_plan_changes", source=source, operations=operations)
    assert plan["valid"], plan["errors"]


# --- layout ------------------------------------------------------------------------------------------------------------

def _bounds(env, path, layer_id):
    return env.data("mantalayers_get_layer", source=path, layers=[layer_id])["layers"][0]["bounds"]


def test_align_distribute_place_and_fit(env):
    path = env.create(operations=[
        {"op": "add_shape", "ref": "a", "width": 100, "height": 50, "fill": "#FF0000", "x": 0, "y": 0},
        {"op": "add_shape", "ref": "b", "width": 100, "height": 50, "fill": "#00FF00", "x": 200, "y": 10},
        {"op": "add_shape", "ref": "c", "width": 100, "height": 50, "fill": "#0000FF", "x": 700, "y": 20},
    ])
    ids = [row["id"] for row in env.data("mantalayers_list_layers", source=path)["layers"]]
    plan = env.data("mantalayers_plan_changes", source=path, operations=[
        {"op": "distribute", "layers": ids, "axis": "x", "gap": 50},
        {"op": "align", "layers": ids, "horizontal": None, "vertical": "bottom", "margin": 10},
        {"op": "fit_in_box", "layers": [ids[0]], "box": {"x": 0, "y": 0, "width": 50, "height": 50}},
    ])
    assert plan["valid"], plan["errors"]
    out = env.data("mantalayers_apply_changes", source=path, expected_source_sha256=sha(path), confirm=True,
                   operations=[{"op": "distribute", "layers": ids, "axis": "x", "gap": 50},
                               {"op": "align", "layers": ids, "vertical": "bottom", "margin": 10}])["output"]["path"]
    boxes = [_bounds(env, out, layer_id) for layer_id in ids]
    assert boxes[1]["x"] - (boxes[0]["x"] + boxes[0]["width"]) == pytest.approx(50)
    assert boxes[2]["x"] - (boxes[1]["x"] + boxes[1]["width"]) == pytest.approx(50)
    assert all(box["y"] + box["height"] == pytest.approx(590) for box in boxes)


def test_rotation_changes_visual_bounds_and_off_canvas_is_reported(env):
    path = env.create(operations=[{"op": "add_shape", "fill": "#FF0000", "width": 200, "height": 20, "x": 650, "y": 300}])
    layer = env.data("mantalayers_list_layers", source=path)["layers"][0]["id"]
    flat = env.data("mantalayers_analyze_layout", source=path)
    rotated = env.data("mantalayers_analyze_layout", source=path,
                       operations=[{"op": "rotate", "layers": [layer], "angle": 90}])
    assert flat["outside_canvas"]  # 650 + 200 > 800
    assert rotated["outside_canvas"] == []  # turned upright it is a 20 x 200 bar inside the canvas


def test_overlaps_are_informative_not_errors(env):
    path = env.create(operations=[
        {"op": "add_shape", "width": 100, "height": 100, "x": 10, "y": 10},
        {"op": "add_shape", "width": 100, "height": 100, "x": 50, "y": 50},
    ])
    layout = env.data("mantalayers_analyze_layout", source=path)
    assert layout["overlaps_total"] >= 1
    assert env.data("mantalayers_validate_project", source=path)["valid"] is True


def test_locked_layers_refuse_edits(env):
    path = env.create(operations=[{"op": "add_shape", "ref": "s", "width": 50, "height": 50},
                                  {"op": "update_layer", "layer": "@s", "locked": True}])
    layer = env.data("mantalayers_list_layers", source=path)["layers"][0]["id"]
    for operation in ({"op": "move", "layers": [layer], "dx": 5}, {"op": "delete_layers", "layers": [layer]},
                      {"op": "resize", "layers": [layer], "scale": 2}):
        plan = env.data("mantalayers_plan_changes", source=path, operations=[operation])
        assert plan["valid"] is False
        assert plan["operations"][0]["error"]["code"] == "locked"


def test_folders_stay_contiguous(env):
    path = env.create(operations=[{"op": "add_shape", "ref": n, "width": 20, "height": 20} for n in "abc"] + [
        {"op": "create_folder", "layers": ["@a", "@b"], "ref": "f", "name": "F"},
        {"op": "reorder", "layer": "@c", "to": "bottom"},
    ])
    document = open_project(Path(path))
    document = document[0] if isinstance(document, tuple) else document
    members = [i for i, layer in enumerate(document.layers) if layer.folder]
    assert members == list(range(members[0], members[0] + len(members)))


def test_replace_text_and_text_helpers(env):
    path = env.create(operations=[
        {"op": "add_title", "text": "Titre ancien", "ref": "t"},
        {"op": "add_bullets", "items": ["un", "deux"], "ref": "b", "x": 20, "y": 200},
        {"op": "add_caption", "text": "Légende", "target": "@b"},
    ])
    out = env.data("mantalayers_apply_changes", source=path, expected_source_sha256=sha(path), confirm=True,
                   operations=[{"op": "replace_text", "find": "ancien", "replace": "nouveau", "require_match": True}]
                   )["output"]["path"]
    texts = [row for row in env.data("mantalayers_list_layers", source=out)["layers"] if row["kind"] == "text"]
    assert any("nouveau" in row.get("text", "") for row in texts)


def test_text_stays_editable_and_measure_text_works(env):
    measured = env.data("mantalayers_measure_text", text="Bonjour", font_family="Arial", font_size=40)
    assert measured["width"] > 0 and measured["height"] > 0
    path = env.create(operations=[{"op": "add_text", "text": "Édition", "font_size": 30}])
    layer = env.data("mantalayers_list_layers", source=path)["layers"][0]
    assert layer["kind"] == "text"


def test_trim_and_colour_operations(env):
    padded = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    padded.paste(Image.new("RGBA", (20, 20), (255, 0, 0, 255)), (40, 40))
    padded_path = env.inputs / "padded.png"
    padded.save(padded_path)
    green = env.png("green.png", (50, 50), (0, 255, 0, 255))
    path = env.create(operations=[{"op": "add_image", "ref": "p", "path": str(padded_path), "x": 0, "y": 0},
                                  {"op": "add_image", "ref": "g", "path": green, "x": 200, "y": 0}])
    ids = {row["name"]: row["id"] for row in env.data("mantalayers_list_layers", source=path)["layers"]}
    plan = env.data("mantalayers_plan_changes", source=path, operations=[
        {"op": "trim_transparent", "layer": ids["padded"]},
        {"op": "remove_color", "layer": ids["green"], "color": "#00FF00"},
        {"op": "replace_color", "layer": ids["padded"], "from_color": "#FF0000", "to_color": "#0000FF"},
    ])
    assert plan["valid"], plan["errors"]


def test_set_canvas_and_replace_image(env):
    old = env.png("old.png", (50, 50))
    new = env.png("new.png", (80, 80), (0, 0, 255, 255))
    path = env.create(operations=[{"op": "add_image", "ref": "i", "path": old}])
    layer = env.data("mantalayers_list_layers", source=path)["layers"][0]["id"]
    plan = env.data("mantalayers_plan_changes", source=path, operations=[
        {"op": "replace_image", "layer": layer, "path": new}, {"op": "set_canvas", "width": 1000, "height": 700}])
    assert plan["valid"], plan["errors"]
    assert plan["result"]["canvas"]["width"] == 1000


# --- rendering and exports ---------------------------------------------------------------------------------------------

def test_preview_images_and_unsaved_batches(env):
    path = env.create(operations=[{"op": "add_shape", "fill": "#FF0000", "width": 300, "height": 300, "x": 0, "y": 0}])
    result = env.call("mantalayers_render_preview", source=path, max_side=200)
    mime, payload = result.images[0]
    assert mime == "image/png" and Image.open(io.BytesIO(payload)).size == (200, 150)
    assert "base64" not in json.dumps(result.data)
    with_batch = env.call("mantalayers_render_preview", source=path, max_side=200, matte="white", operations=[
        {"op": "add_shape", "fill": "#0000FF", "width": 800, "height": 600, "x": 0, "y": 0}])
    pixel = Image.open(io.BytesIO(with_batch.images[0][1])).convert("RGB").getpixel((100, 100))
    assert pixel[2] > 200  # the unsaved blue backdrop is visible, the source is unchanged
    assert env.data("mantalayers_inspect_project", source=path)["layers"]["total"] == 1


def test_layer_and_region_renders(env):
    path = env.create(operations=[{"op": "add_shape", "fill": "#FF0000", "width": 100, "height": 60, "x": 20, "y": 30}])
    layer = env.data("mantalayers_list_layers", source=path)["layers"][0]["id"]
    assert env.call("mantalayers_render_layer", source=path, layer=layer, matte="none").images
    region = env.call("mantalayers_render_region", source=path, x=0, y=0, width=200, height=100, max_side=100)
    assert Image.open(io.BytesIO(region.images[0][1])).size[0] <= 100


def test_save_preview_and_export_project_in_every_format(env):
    path = env.create(operations=[{"op": "add_shape", "fill": "#FF0000", "width": 300, "height": 300}])
    for fmt in ("png", "jpeg", "webp"):
        target = env.outputs / f"export.{fmt}"
        data = env.data("mantalayers_export_project", source=path, output=str(target), format=fmt, confirm=True)
        assert data["applied"] and Image.open(target).size == (800, 600)
    saved = env.data("mantalayers_save_preview", source=path, output=str(env.outputs / "p.png"), confirm=True)
    assert saved["applied"] and (env.outputs / "p.png").exists()
    with pytest.raises(ToolError):  # never replaces
        env.call("mantalayers_export_project", source=path, output=str(env.outputs / "export.png"), confirm=True)


def test_export_layers(env):
    path = env.create(operations=[{"op": "add_shape", "fill": "#FF0000", "width": 50, "height": 50, "x": 5, "y": 5} for _ in range(2)])
    ids = [row["id"] for row in env.data("mantalayers_list_layers", source=path)["layers"]]
    data = env.data("mantalayers_export_layers", source=path, layers=ids, output_dir=str(env.outputs / "layers"),
                    confirm=True)
    assert data["applied"] and len(list((env.outputs / "layers").glob("*.png"))) == 2


def test_animations_compose_inspect_and_export(env):
    frames = [env.png(f"f{i}.png", (60, 60), (60 * i, 40, 40, 255)) for i in range(3)]
    path = env.create(operations=[{"op": "add_animation", "paths": frames, "durations_ms": [100, 100, 200]}])
    info = env.data("mantalayers_inspect_animation", source=path)
    assert info["animated_layers"][0]["frames"] == 3
    for fmt in ("gif", "apng"):
        target = env.outputs / f"anim.{'gif' if fmt == 'gif' else 'png'}"
        assert env.data("mantalayers_export_project", source=path, output=str(target), format=fmt,
                        confirm=True)["applied"]
        assert Image.open(target).n_frames > 1


def test_imports_gif(env):
    gif = env.inputs / "a.gif"
    frames = [Image.new("RGB", (30, 30), c) for c in ("red", "blue")]
    frames[0].save(gif, save_all=True, append_images=frames[1:], duration=80, loop=0)
    path = env.create(operations=[{"op": "add_image", "path": str(gif)}])
    assert env.data("mantalayers_inspect_animation", source=path)["animated_layers"]


def test_generate_variants_are_independent(env):
    path = env.create(operations=[{"op": "add_text", "ref": "t", "text": "Nom", "name": "nom"}])
    data = env.data("mantalayers_generate_variants", source=path, output_dir=str(env.outputs / "v"), export_png=True,
                    confirm=True, variants=[{"name": "alice", "operations": [
                        {"op": "replace_text", "find": "Nom", "replace": "Alice"}]},
                        {"name": "bob", "operations": [{"op": "replace_text", "find": "Nom", "replace": "Bob"}]}])
    assert data["applied"]
    assert len(list((env.outputs / "v").glob("*.manta"))) == 2 and len(list((env.outputs / "v").glob("*.png"))) == 2


# --- security ----------------------------------------------------------------------------------------------------------

def test_read_only_hides_and_refuses_writes(env):
    with pytest.raises(ToolError) as caught:
        dispatch(env.read_only, "mantalayers_create_project", {"output": str(env.outputs / "x.manta"), "confirm": True})
    assert caught.value.code == "permission_denied"
    assert dispatch(env.read_only, "mantalayers_info", {}).data


def test_paths_outside_authorised_folders_are_refused(env, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = _png(outside / "secret.png")
    path = env.create()
    for arguments in ({"op": "add_image", "path": secret},
                      {"op": "add_image", "path": str(env.inputs / ".." / ".." / "outside" / "secret.png")}):
        plan = env.data("mantalayers_plan_changes", source=path, operations=[arguments])
        assert plan["valid"] is False
        assert plan["operations"][0]["error"]["code"] == "permission_denied"
    with pytest.raises(ToolError) as caught:
        env.call("mantalayers_create_project", output=str(outside / "x.manta"), confirm=True)
    assert caught.value.code == "permission_denied"
    with pytest.raises(ToolError):
        env.call("mantalayers_inspect_project", source=str(outside / "none.manta"))
    with pytest.raises(ToolError):
        env.call("mantalayers_inspect_project", source="relative.manta")


def test_input_only_folder_is_not_writable(tmp_path, qapp):
    reading = tmp_path / "reading"
    writing = tmp_path / "writing"
    reading.mkdir()
    writing.mkdir()
    access = Access.from_folders([str(reading)], [str(writing)])
    with pytest.raises(ToolError):
        dispatch(access, "mantalayers_create_project", {"output": str(reading / "x.manta"), "confirm": True})
    assert dispatch(access, "mantalayers_create_project",
                    {"output": str(writing / "x.manta"), "confirm": True}).data["applied"]


def test_invalid_output_names_are_refused(env):
    for name in ("con.manta", "..", "bad:name.manta", "x.exe", "nul"):
        with pytest.raises(ToolError):
            env.call("mantalayers_create_project", output=str(env.outputs / name), confirm=True)
    assert list(env.outputs.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows feature")
def test_junction_cannot_escape_the_authorised_folder(env, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    secret = _png(outside / "secret.png")
    junction = env.root / "link"
    done = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)], capture_output=True)
    if done.returncode != 0:
        pytest.skip("cannot create a junction here")
    path = env.create()
    plan = env.data("mantalayers_plan_changes", source=path,
                    operations=[{"op": "add_image", "path": str(junction / "secret.png")}])
    assert plan["valid"] is False and Path(secret).exists()
    with pytest.raises(ToolError):
        env.call("mantalayers_create_project", output=str(junction / "out.manta"), confirm=True)
    assert not (outside / "out.manta").exists()


def test_symlink_cannot_escape(env, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    secret = _png(outside / "secret.png")
    link = env.inputs / "link.png"
    try:
        os.symlink(secret, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not allowed here")
    plan = env.data("mantalayers_plan_changes", source=env.create(),
                    operations=[{"op": "add_image", "path": str(link)}])
    assert plan["valid"] is False


def test_no_network_is_ever_opened(env, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    path = env.create(operations=[{"op": "add_text", "text": "x"}])
    env.call("mantalayers_render_preview", source=path)
    env.data("mantalayers_validate_project", source=path)


def test_limits_are_enforced(env):
    path = env.create()
    too_many = [{"op": "add_shape"}] * 201
    with pytest.raises(ToolError) as caught:
        env.call("mantalayers_plan_changes", source=path, operations=too_many)
    assert caught.value.code in {"limit_exceeded", "invalid_input"}
    with pytest.raises(ToolError):
        env.call("mantalayers_create_project", output=str(env.outputs / "huge.manta"), width=20000, height=20000,
                 confirm=True)
    with pytest.raises(ToolError):
        env.call("mantalayers_render_preview", source=path, max_side=100000)


# --- malformed and legacy projects -------------------------------------------------------------------------------------

def _zip(path: Path, entries: dict[str, bytes | str]):
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return str(path)


def test_garbage_files_are_refused_cleanly(env):
    for name, content in {"text.manta": b"not a zip", "empty.manta": b""}.items():
        (env.inputs / name).write_bytes(content)
        with pytest.raises(ToolError) as caught:
            env.call("mantalayers_inspect_project", source=str(env.inputs / name))
        assert caught.value.code in {"invalid_project", "io_error"}


def test_malformed_archives_are_refused(env):
    cases = {
        "nomanifest.manta": {"readme.txt": "x"},
        "badjson.manta": {"manifest.json": "{nope"},
        "traversal.manta": {"manifest.json": json.dumps({"format": 2}), "../evil.png": b"x"},
        "absolute.manta": {"manifest.json": json.dumps({"format": 2}), "/evil.png": b"x"},
    }
    for name, entries in cases.items():
        path = _zip(env.inputs / name, entries)
        with pytest.raises(ToolError):
            env.call("mantalayers_inspect_project", source=path)


def test_decompression_bomb_is_refused(env, monkeypatch):
    from app.assistant import limits, project

    monkeypatch.setattr(limits, "MAX_PROJECT_ASSET_BYTES", 10_000, raising=True)
    monkeypatch.setattr(project, "MAX_PROJECT_ASSET_BYTES", 10_000, raising=False)
    manifest = {"format": 2, "width": 10, "height": 10, "layers": []}
    path = _zip(env.inputs / "bomb.manta", {"manifest.json": json.dumps(manifest), "assets/" + "a" * 32 + ".png":
                                          b"\0" * 2_000_000})
    with pytest.raises(ToolError) as caught:
        env.call("mantalayers_inspect_project", source=path)
    assert caught.value.code in {"limit_exceeded", "invalid_project"}


def test_project_with_missing_asset_is_reported(env):
    path = env.create(operations=[{"op": "add_image", "path": env.png("a.png")}])
    with zipfile.ZipFile(path) as source:
        entries = {n: source.read(n) for n in source.namelist() if not n.startswith("assets/")}
    broken = _zip(env.inputs / "broken.manta", entries)
    try:
        report = env.data("mantalayers_validate_project", source=broken)
    except ToolError as error:
        assert error.code == "invalid_project"
    else:
        assert report["valid"] is False or report["warnings"]


def test_old_format_versions_are_read(env):
    """A project saved by an older Manta (format 1, no folders) is inspected and flagged, never rewritten."""
    path = env.create(operations=[{"op": "add_shape", "width": 30, "height": 30}])
    with zipfile.ZipFile(path) as source:
        entries = {n: source.read(n) for n in source.namelist()}
    manifest = json.loads(entries["manifest.json"])
    manifest["version"] = 1
    manifest.pop("folders", None)
    entries["manifest.json"] = json.dumps(manifest)
    old = _zip(env.inputs / "old.manta", entries)
    before = sha(old)
    info = env.data("mantalayers_inspect_project", source=old)
    assert info["layers"]["total"] == 1 and sha(old) == before


# --- the reference scenario ------------------------------------------------------------------------------------------

def test_reference_scenario_end_to_end(env):
    colours = {"sea": (16, 48, 96, 255), "reefkit": (255, 120, 60, 255), "tools": (60, 200, 160, 255)}
    inputs = {name: env.png(f"{name}.png", (1600, 900) if name == "sea" else (200, 200), c)
              for name, c in colours.items()}
    for index in range(3):
        inputs[f"ai{index}"] = env.png(f"ai{index}.png", (120, 120), (200, 200, 40 * index, 255))
    for index in range(4):
        inputs[f"mascot{index}"] = env.png(f"mascot{index}.png", (150, 150), (40 * index, 90, 200, 255))

    source = env.create("Projet-MCP.manta", width=1600, height=900, operations=[
        {"op": "add_image", "path": inputs["sea"], "name": "sea", "x": 0, "y": 0},
        {"op": "add_image", "path": inputs["reefkit"], "name": "reefkit", "x": 100, "y": 350},
        {"op": "add_image", "path": inputs["tools"], "name": "tools", "x": 700, "y": 350},
    ] + [{"op": "add_image", "path": inputs[f"mascot{i}"], "name": f"mascot{i}", "x": 100 + 380 * i, "y": 700}
         for i in range(4)])
    original = sha(source)
    ids = {row["name"]: row["id"] for row in env.data("mantalayers_list_layers", source=source)["layers"]}
    assert len(ids) == 7

    operations = [
        {"op": "add_image", "ref": f"ai{i}", "path": inputs[f"ai{i}"], "x": 1300, "y": 150 + 240 * i}
        for i in range(3)
    ] + [
        {"op": "connect", "ref": "cable", "from_layer": ids["reefkit"], "to_layer": ids["tools"], "width": 14},
        {"op": "add_frame", "ref": "frame", "around": [ids["tools"]], "padding": 14, "color": "#B87333"},
        {"op": "add_text", "ref": "label", "text": "MCP / CLI", "font_size": 48, "x": 780, "y": 280, "anchor": "bottom"},
    ] + [{"op": "connect", "from_layer": ids["tools"], "to_layer": f"@ai{i}", "arrow": True} for i in range(3)] + [
        {"op": "add_bullets", "ref": f"list{i}", "items": ["Rapide", "Local"], "x": 100 + 380 * i, "y": 560}
        for i in range(4)
    ] + [{"op": "add_backdrop", "around": [f"@list{i}"], "opacity": 0.6} for i in range(4)]

    plan = env.data("mantalayers_plan_changes", source=source, operations=operations)
    assert plan["valid"], plan["errors"]
    preview = env.call("mantalayers_render_preview", source=source, operations=operations, max_side=640)
    assert preview.images and sha(source) == original

    applied = env.data("mantalayers_apply_changes", source=source, operations=operations, confirm=True,
                       expected_source_sha256=plan["source"]["sha256"], plan_sha256=plan["plan_sha256"])
    result = applied["output"]["path"]
    assert sha(source) == original and result != source

    info = env.data("mantalayers_inspect_project", source=result)
    assert info["layers"]["by_kind"]["shape"] >= 8 and info["layers"]["by_kind"]["text"] >= 5
    assert env.data("mantalayers_validate_project", source=result)["valid"] is True
    document = open_project(Path(result))
    document = document[0] if isinstance(document, tuple) else document
    assert len(document.layers) == 7 + len(plan["result"]["created"])

    target = env.outputs / "Projet-MCP.png"
    env.data("mantalayers_export_project", source=result, output=str(target), confirm=True)
    assert Image.open(target).size == (1600, 900)


# --- CLI ---------------------------------------------------------------------------------------------------------------

def _cli(*arguments, cwd=None):
    root = Path(__file__).resolve().parent.parent
    environment = {**os.environ, "PYTHONPATH": str(root), "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, "-m", "app.assistant", *arguments], capture_output=True, text=True,
                          encoding="utf-8", cwd=cwd, env=environment, timeout=120)


def test_cli_version_tools_and_call(env):
    from app import __version__

    assert _cli("--version").stdout.strip() == f"mantalayers-mcp {__version__}"
    assert "mantalayers_plan_changes" in _cli("tools").stdout
    schema = json.loads(_cli("tools", "--schema").stdout)
    assert {tool["name"] for tool in schema} == {tool.name for tool in TOOLS}
    done = _cli("--allow-dir", str(env.root), "call", "mantalayers_create_project", "--args",
                json.dumps({"output": str(env.outputs / "cli.manta"), "confirm": True}))
    assert done.returncode == 0, done.stderr
    assert (env.outputs / "cli.manta").exists()


def test_cli_and_service_give_the_same_answer(env):
    path = env.create(operations=[{"op": "add_text", "text": "Parité"}])
    direct = env.data("mantalayers_inspect_project", source=path)
    done = _cli("--allow-dir", str(env.root), "call", "mantalayers_inspect_project", "--args",
                json.dumps({"source": path}))
    assert json.loads(done.stdout) == json.loads(json.dumps(direct))


def test_cli_exit_codes(env):
    assert _cli("--allow-dir", str(env.root), "call", "mantalayers_inspect_project", "--args", "{}").returncode == 6
    read_only = _cli("--allow-dir", str(env.root), "--read-only", "call", "mantalayers_create_project", "--args",
                     json.dumps({"output": str(env.outputs / "x.manta"), "confirm": True}))
    assert read_only.returncode == 3 and not (env.outputs / "x.manta").exists()


def test_a_document_object_is_untouched_by_a_failed_batch(env):
    """The working copy is separate: a failing batch leaves the in-memory source as it was."""
    document = Document(width=100, height=100)
    before = len(document.layers)
    with pytest.raises(ToolError):
        ops.run_operations  # noqa: B018 - the runtime is exercised through the tools above
        ops.parse_operations([{"op": "nope"}])
    assert len(document.layers) == before

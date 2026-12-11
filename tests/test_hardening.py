"""Projets forgés ou volumineux : limites de lecture, et aller-retour .manta complet."""
import io

import pytest
from PIL import Image

from app import selection
from app.model import MAX_FILLS, MAX_LAYER_POINTS, MAX_STROKES, Document, Layer
from app.storage import open_project, save_project


def png(width, height, mode="RGBA"):
    data = io.BytesIO()
    Image.new(mode, (width, height)).save(data, format="PNG")
    return data.getvalue()


def test_a_forged_oversized_asset_is_refused_before_decoding():
    bomb = png(12000, 12000, "1")  # une centaine de Mpx, quelques Ko compressés
    assert len(bomb) < 1_000_000
    with pytest.raises(Image.DecompressionBombError):
        selection.decode(bomb)


@pytest.mark.filterwarnings("ignore::PIL.Image.DecompressionBombWarning")
def test_an_image_at_the_size_limit_still_opens():
    assert selection.decode(png(8192, 8192, "1")).size == (8192, 8192)


def test_strokes_fills_and_points_are_capped_when_read():
    stroke = {"points": [[0.0, 0.0]] * 100_000, "size": 4}
    fill = {"source": "#FFFFFF", "target": "#000000", "x": 1, "y": 1}
    layer = Layer.from_dict({"kind": "text", "eraser_strokes": [stroke] * (MAX_STROKES + 50),
                             "color_fills": [fill] * (MAX_FILLS + 50)})
    assert len(layer.eraser_strokes) == min(MAX_STROKES, MAX_LAYER_POINTS // 100_000)
    assert sum(len(item["points"]) for item in layer.eraser_strokes) <= MAX_LAYER_POINTS
    assert len(layer.color_fills) == MAX_FILLS


def test_a_complete_project_survives_save_and_reopen(tmp_path):
    document = Document(300, 200, background="#112233")
    image = document.add_image_bytes(png(20, 10), "image", center=False)
    image.lock_ratio, image.flip_horizontal, image.flip_vertical = False, True, True
    image.sx, image.sy, image.rotation, image.opacity = 0.5, 2.0, 33.0, 0.6
    image.eraser_strokes.append({"points": [[1.0, 2.0], [4.0, 2.0]], "size": 3, "shape": "circle",
                                 "pixel_art": False, "hardness": 50, "opacity": 80, "pixel_centered": True})
    image.eraser_strokes.append({"points": [[2.0, 2.0]], "size": 2, "shape": "square", "pixel_art": True, "hardness": 100,
                                 "opacity": 100, "tool": "pencil", "color": "#FF0000", "pixel_centered": True})
    image.color_fills.append({"mode": "global", "source": "#FFFFFF", "target": "#00FF00", "x": 0, "y": 0,
                              "tolerance": 12, "preserve_shading": True, "after_strokes": 1})
    text = document.add_text("Manta")
    text.text_deformation, text.curve_intensity, text.character_spacing = "arc", 40.0, 2.0
    text.lock_ratio = True
    document.create_folder([image.id, text.id], "Dossier")
    path = tmp_path / "complet.manta"
    save_project(document, path)
    reopened = open_project(path)
    after = reopened.manifest()
    assert after == document.manifest()
    assert reopened.layer(image.id).lock_ratio is False


def test_layer_clone_is_independent_for_every_mutable_field():
    layer = Layer(eraser_strokes=[{"points": [[1.0, 1.0]]}], color_fills=[{"x": 1}], frame_durations=[10, 20],
                  color_replacements={"#FFFFFF": "#000000"}, text_warp={"a": [1]})
    other = layer.clone()
    assert other == layer
    other.eraser_strokes.append({})
    other.color_fills.append({})
    other.frame_durations.append(5)
    other.color_replacements["#111111"] = "#222222"
    other.path_controls[0][0] += 1
    other.text_warp["a"].append(2)
    assert (len(layer.eraser_strokes), len(layer.color_fills), len(layer.frame_durations)) == (1, 1, 2)
    assert layer.color_replacements == {"#FFFFFF": "#000000"} and layer.text_warp == {"a": [1]}
    assert layer.path_controls != other.path_controls

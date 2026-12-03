import hashlib
import json
from pathlib import Path


FILTER_CHOICES = {
    "presentation": ("female", "male"),
    "age": ("child", "young", "middle", "older"),
    "look": ("east_asian", "deep", "fair", "olive"),
    "face_shape": ("round", "oval", "narrow", "angular"),
}
DEFAULT_PRESET_ID = "portrait-01"
DEMO_ACTOR_ID = "portrait-25"
DEMO_BYSTANDER_ID = "portrait-24"


def list_presets(root, **filters):
    catalog = Path(root) / "fixtures/demo/presets.json"
    presets = json.loads(catalog.read_text(encoding="utf-8"))
    active = {field: value for field, value in filters.items() if value is not None}
    return [preset for preset in presets if all(preset.get(field) == value for field, value in active.items())]


def resolve_preset(root, preset_id=DEFAULT_PRESET_ID):
    if preset_id == "default":
        preset_id = DEFAULT_PRESET_ID
    for preset in list_presets(root):
        if preset["id"] == preset_id:
            fixtures = (Path(root) / "fixtures/demo").resolve()
            image = (fixtures / preset["image"]).resolve()
            if not image.is_relative_to(fixtures) or not image.is_file():
                raise ValueError(f"Replacement preset image is missing or outside the fixtures: {preset_id}")
            with image.open("rb") as image_bytes:
                digest = hashlib.file_digest(image_bytes, "sha256").hexdigest()
            return image, {
                "preset_id": preset_id,
                "image": image.relative_to(fixtures.parent.parent).as_posix(),
                "sha256": digest,
            }
    raise ValueError(f"Unknown replacement preset: {preset_id}. Run the presets command for available IDs.")

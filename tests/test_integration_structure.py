"""Structural & metadata validation tests for the Home Assistant HACS integration."""

from __future__ import annotations

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMP = ROOT / "custom_components" / "marstek_tibber_batterycontrol"


def _flatten_keys(obj: dict, prefix: str = "") -> set[str]:
    keys: set[str] = set()
    for k, v in obj.items():
        full = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            keys.update(_flatten_keys(v, full))
        else:
            keys.add(full)
    return keys


def test_manifests_and_hacs_json_valid() -> None:
    """Validate hacs.json and manifest.json required fields."""
    hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
    manifest = json.loads((COMP / "manifest.json").read_text(encoding="utf-8"))

    assert hacs["name"]
    assert manifest["domain"] == "marstek_tibber_batterycontrol"
    assert manifest["config_flow"] is True
    assert manifest["version"]
    assert isinstance(manifest["requirements"], list)


def test_translations_have_identical_keys_and_cover_all_entities() -> None:
    """Ensure strings.json and en.json match completely and cover every entity."""
    strings = json.loads((COMP / "strings.json").read_text(encoding="utf-8"))
    en = json.loads((COMP / "translations" / "en.json").read_text(encoding="utf-8"))

    assert _flatten_keys(strings) == _flatten_keys(en)

    # Extract all translation_key="..." string literals from platform files via AST
    for platform in ("sensor", "binary_sensor", "switch", "select", "number", "button"):
        source = (COMP / f"{platform}.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        found_keys: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "translation_key":
                assert isinstance(node.value, ast.Constant)
                found_keys.add(str(node.value.value))
        assert found_keys, f"Expected translation keys in {platform}.py"
        translated_keys = set(en["entity"][platform].keys())
        assert found_keys <= translated_keys, (
            f"Missing {platform} translations: {found_keys - translated_keys}"
        )


def test_all_python_files_parse_cleanly() -> None:
    """Ensure every Python file in the component and test suite has valid syntax."""
    py_files = list(COMP.rglob("*.py")) + list((ROOT / "tests").rglob("*.py"))
    assert len(py_files) >= 15
    for path in py_files:
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_brand_icons_exist_and_have_valid_png_headers() -> None:
    """Verify HA 2026.3+ local brand icons exist as valid PNGs."""
    brand_dir = COMP / "brand"
    for filename in ("icon.png", "icon@2x.png", "logo.png", "logo@2x.png"):
        path = brand_dir / filename
        assert path.is_file(), f"Missing brand asset: {path}"
        data = path.read_bytes()
        # Standard PNG magic bytes
        assert data[:8] == b"\x89PNG\r\n\x1a\n"


def test_device_grouping_roles_and_unique_id_stability() -> None:
    """Ensure logical sub-devices exist and entity unique_id pattern stays backward-compatible."""
    entity_src = (COMP / "entity.py").read_text(encoding="utf-8")
    assert 'self._attr_unique_id = f"{coordinator.entry.entry_id}_{key}"' in entity_src
    for role in ("CONTROLLER", "SIMULATION", "PULSE", "SHELLY_EMULATOR"):
        assert f"{role} =" in entity_src
    assert "via_device=primary_id" in entity_src

    # Verify sub-devices are actually wired across entity platforms
    assert "DeviceRole.SIMULATION" in (COMP / "sensor.py").read_text(encoding="utf-8")
    assert "DeviceRole.PULSE" in (COMP / "sensor.py").read_text(encoding="utf-8")
    assert "DeviceRole.SHELLY_EMULATOR" in (COMP / "sensor.py").read_text(encoding="utf-8")
    assert "DeviceRole.SIMULATION" in (COMP / "switch.py").read_text(encoding="utf-8")
    assert "DeviceRole.SHELLY_EMULATOR" in (COMP / "switch.py").read_text(encoding="utf-8")
    assert "DeviceRole.SIMULATION" in (COMP / "button.py").read_text(encoding="utf-8")
    assert "DeviceRole.PULSE" in (COMP / "binary_sensor.py").read_text(encoding="utf-8")
    assert "DeviceRole.SHELLY_EMULATOR" in (COMP / "binary_sensor.py").read_text(encoding="utf-8")
    assert "EntityCategory.CONFIG" in (COMP / "number.py").read_text(encoding="utf-8")


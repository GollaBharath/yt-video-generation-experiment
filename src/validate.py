"""Scene graph validator — two-pass: JSON Schema + template ID cross-check."""
import json
import sys
from pathlib import Path

import jsonschema


SCHEMA_PATH = Path(__file__).parent.parent / "schemas" / "scene_graph.schema.json"
TEMPLATE_REGISTRY_PATH = Path(__file__).parent.parent / "templates" / "registry.json"


def validate(scene_graph_path: str) -> list[str]:
    """Validate a scene graph JSON file. Returns a list of error strings (empty = valid)."""
    errors: list[str] = []

    with open(scene_graph_path) as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError as e:
            return [f"Invalid JSON: {e}"]

    with open(SCHEMA_PATH) as f:
        schema = json.load(f)

    # Pass 1: JSON Schema validation
    validator = jsonschema.Draft202012Validator(schema)
    for error in sorted(validator.iter_errors(data), key=lambda e: list(e.path)):
        errors.append(f"Schema error at {list(error.path)}: {error.message}")

    # Pass 2: Template ID cross-check
    template_ids: set[str] = set()
    if TEMPLATE_REGISTRY_PATH.exists():
        with open(TEMPLATE_REGISTRY_PATH) as f:
            registry = json.load(f)
        template_ids = {entry["id"] for entry in registry.get("templates", [])}

    for i, scene in enumerate(data.get("scenes", [])):
        ref = scene.get("template_ref")
        if ref and ref not in template_ids:
            errors.append(f"Scene {i}: template_ref '{ref}' not found in templates/registry.json")

    return errors


def main():
    if len(sys.argv) < 2:
        print("Usage: validate.py <scene_graph.json>", file=sys.stderr)
        sys.exit(1)

    path = sys.argv[1]
    errors = validate(path)
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        sys.exit(1)
    else:
        print(f"OK: {path} is valid")
        sys.exit(0)


if __name__ == "__main__":
    main()

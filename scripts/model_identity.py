"""Fail closed when DeepSeek's serving alias or backend identity changes."""

import json
from pathlib import Path


class ModelChanged(RuntimeError):
    pass


def verify_catalog(model, catalog):
    expected = model["expected_release"]
    entry = next((entry for entry in catalog["data"] if entry["id"] == model["api_model"]), {})
    if entry.get("name") != expected:
        raise ModelChanged(f"Expected {expected!r}; provider advertised {entry.get('name')!r}. Stop.")
    return entry


def verify_response(model, response, lock_path):
    alias = response.get("model")
    fingerprint = response.get("system_fingerprint")
    if alias != model["api_model"] or not fingerprint:
        raise ModelChanged("Missing response fingerprint or unexpected response model. Stop.")
    observation = {
        "alias": alias, "release": model["expected_release"], "fingerprint": fingerprint,
    }
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with lock_path.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(observation, sort_keys=True) + "\n")
    except FileExistsError:
        if json.loads(lock_path.read_text(encoding="utf-8")) != observation:
            raise ModelChanged("DeepSeek backend fingerprint or model changed. Stop.")

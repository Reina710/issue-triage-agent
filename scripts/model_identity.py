"""Check the dated Bailian snapshot and the identity visible to callers."""

from datetime import date, datetime, timezone
import json
from pathlib import Path
import re


class ModelChanged(RuntimeError):
    pass


def verify_model_window(config):
    model = config["model"]
    match = re.fullmatch(r"qwen[\w.-]*-(\d{4}-\d{2}-\d{2})", model["api_model"])
    if not match:
        raise ModelChanged("Bailian experiments require a dated Qwen snapshot ID.")
    release = date.fromisoformat(model["released_on"])
    if date.fromisoformat(match[1]) > release:
        raise ValueError("The snapshot date is later than its public release.")
    heldout_from = datetime.fromisoformat(config["data"]["heldout_from"]).astimezone(timezone.utc)
    if heldout_from.date() <= release:
        raise ValueError("The frozen holdout must start after the model's entire release day.")


def verify_response(model, response, lock_path):
    observed = response.get("model")
    if observed != model["api_model"]:
        raise ModelChanged(f"Expected {model['api_model']!r}, received {observed!r}. Stop.")
    # Bailian can return null or an empty string for an unexposed fingerprint.
    observation = {
        "provider": model["provider"], "region": model["region"], "snapshot": observed,
        "fingerprint": response.get("system_fingerprint") or None,
    }
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with lock_path.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(observation, sort_keys=True) + "\n")
    except FileExistsError:
        if json.loads(lock_path.read_text(encoding="utf-8")) != observation:
            raise ModelChanged("The recorded Bailian snapshot or observable backend fingerprint changed. Stop.")

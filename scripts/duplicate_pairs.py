"""Verify duplicate candidates using a pinned duplicate-question classifier and as-of report text."""

import math
import re
from difflib import SequenceMatcher
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from history_routes import mentioned, score as route_score
from m2_search import check_time, redact
from pair_encoder import PairEncoder, digest
from similar_reports import reproduction_keys, terms_for, useful_body

MODEL = "cross-encoder/quora-distilroberta-base"
REVISION = "f62e7a4b20b97195c2868e53ec59126df5eac743"
ASSETS = {
    "tokenizer.json": "2bb1a22cfbe25b8e5a232b7fc4d7fc5073923b45724a5f813b00811bb6620f66",
    "onnx/model_quint8_avx2.onnx": "9bab6d0016bcfc2c24c9bc0f747a9a6ceb53f262738ea1df3144aa7a764c1ce5",
}
ERROR = re.compile(r"\b(?:\w+(?:Error|Exception)|ERR_[A-Z_0-9]{3,60}|TS[0-9]{3,6})\b")
INLINE = re.compile(r"(?<!\x60)\x60([A-Za-z_$][\w.$/-]{2,64})\x60(?!\x60)")
GENERIC = {
    "basemodel",
    "vite.config.ts",
    "vite.config.js",
    "vite",
    "pydantic",
    "validationerror",
    "undefined",
    "true",
    "false",
    "none",
}
FENCE = re.compile(r"(?:\x60{3}|~~~)[^\n]*\n.*?(?:\x60{3}|~~~|\Z)", re.S)
URL = re.compile(r"https?://[^\s<>()]+")


def prepare(folder):
    folder.mkdir(parents=True, exist_ok=True)
    for name, expected in ASSETS.items():
        dest = folder / Path(name).name
        if dest.is_file() and digest(dest) == expected:
            continue
        with NamedTemporaryFile(dir=folder, delete=False) as tmp:
            staging = Path(tmp.name)
        try:
            with (
                urlopen(
                    f"https://huggingface.co/{MODEL}/resolve/{REVISION}/{name}",
                    timeout=60,
                ) as response,
                staging.open("wb") as out,
            ):
                while block := response.read(1024 * 1024):
                    out.write(block)
            if digest(staging) != expected:
                raise ValueError("Unexpected duplicate verifier asset.")
            staging.replace(dest)
        finally:
            staging.unlink(missing_ok=True)


class QuestionEncoder(PairEncoder):
    def __init__(self, folder):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        if any(digest(folder / Path(n).name) != h for n, h in ASSETS.items()):
            raise ValueError("Unexpected duplicate verifier asset.")
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=160)
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 3
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(folder / "model_quint8_avx2.onnx"),
            opts,
            providers=["CPUExecutionProvider"],
        )
        self.inputs = {v.name for v in self.session.get_inputs()}


def sigmoid(value):
    return 1 / (1 + math.exp(-max(-40, min(40, value))))


def describe(title, body):
    title = " ".join(redact(title[:500]).split())
    body = redact(body[:3600])
    plain = " ".join(URL.sub(" ", useful_body(FENCE.sub(" ", body))).split())[:520]
    text = title + "\n" + body
    words = {w for w in terms_for(title, 55) if " " not in w and "/" not in w}
    symbols = {
        t.removeprefix("symbol/")
        for t in terms_for(title + "\n" + useful_body(body), 200)
        if t.startswith("symbol/")
    }
    symbols.update(w.casefold() for w in INLINE.findall(text))
    return {
        "title": title,
        "summary": title + ". " + plain,
        "words": words,
        "symbols": symbols - GENERIC,
        "errors": {v.casefold() for v in ERROR.findall(text)} - GENERIC,
        "repro": reproduction_keys(text),
    }


def overlap(a, b):
    return len(a & b) / max(1, math.sqrt(len(a) * len(b)))


def visible_text(history, n, when):
    row = history.get(n)
    if not row or row["created"] >= when:
        return None
    title = next((v for start, v in reversed(row["titles"]) if start < when), None)
    if title is None:
        return None
    return describe(title, row["body"] if row["body_since"] < when else "")


def pair_features(
    model, history, repo, number, when, initial, shortlist, weights, deadline
):
    current = describe(initial["title"], initial["body"])
    refs = mentioned(initial["title"] + "\n" + initial["body"], repo)
    docs = []
    for row in shortlist:
        n = row["issue"]
        previous = visible_text(history, n, when)
        if n != number and previous is not None:
            docs.append((row, previous))
    if not docs:
        return []
    check_time(deadline)
    title = model.scores(current["title"], [old["title"] for _, old in docs], deadline)
    summary = model.scores(
        current["summary"], [old["summary"] for _, old in docs], deadline
    )
    results = []
    for (row, old), a, b in zip(docs, title, summary, strict=True):
        n = row["issue"]
        words = overlap(current["words"], old["words"])
        symbols = current["symbols"] & old["symbols"]
        errors = current["errors"] & old["errors"]
        repro = current["repro"] & old["repro"]
        left, right = current["title"].casefold(), old["title"].casefold()
        similarity = SequenceMatcher(None, left, right, autojunk=False).ratio()
        probs = (sigmoid(a), sigmoid(b))
        vector = [
            *probs,
            min(probs),
            words,
            similarity,
            overlap(current["symbols"], old["symbols"]),
            min(1, len(symbols) / 3),
            float(bool(errors)),
            float(bool(repro)),
            float(n in refs),
            float(left == right and len(current["words"]) >= 3),
        ]
        results.append(
            {
                "issue": n,
                "pair": [round(x, 7) for x in vector],
                "prior": round(route_score(row, weights), 7)
                if "depth" in row
                else None,
                "route": row.get("depth", []),
                "direct": n in refs,
            }
        )
    check_time(deadline)
    return results


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model-dir", required=True, type=Path)
    prepare(p.parse_args().model_dir)

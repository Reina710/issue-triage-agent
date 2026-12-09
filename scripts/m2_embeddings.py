"""Pinned BGE-M3 dense title embeddings with a local, content-addressed cache."""

import argparse
import sqlite3
from hashlib import file_digest, sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock, Timer
from time import monotonic
from urllib.request import urlopen

REVISION = "4de13258303883538bd53b696b452bf8099f0858"
ASSETS = {
    "tokenizer.json": "6710678b12670bc442b99edc952c4d996ae309a7020c1fa0096dd245c2faf790",
    "onnx/model_quantized.onnx": "0826f8c1ab9edf1801db86c61919d4d108e8bfc0b809ec823ad366882ff0b77d",
}


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def prepare_assets(folder):
    folder.mkdir(parents=True, exist_ok=True)
    for name, expected in ASSETS.items():
        path = folder / Path(name).name
        if path.exists() and digest(path) == expected:
            continue
        url = f"https://huggingface.co/Xenova/bge-m3/resolve/{REVISION}/{name}"
        with NamedTemporaryFile(dir=folder, delete=False) as temp:
            tmp = Path(temp.name)
        try:
            with urlopen(url, timeout=90) as source, tmp.open("wb") as target:
                while block := source.read(1024 * 1024):
                    target.write(block)
            if digest(tmp) != expected:
                raise ValueError("Embedding asset failed its pinned SHA-256 check.")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


class Encoder:
    def __init__(self, folder):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        for name, expected in ASSETS.items():
            if digest(folder / Path(name).name) != expected:
                raise ValueError("Unexpected BGE-M3 asset. Run the asset preparation command.")
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=64)
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(folder / "model_quantized.onnx"), options, providers=["CPUExecutionProvider"]
        )
        self.output_name = self.session.get_outputs()[0].name
        self.guard = Lock()
        self.db = sqlite3.connect(folder / f"vectors-{REVISION}-cls64.sqlite", check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS vectors (id BLOB PRIMARY KEY, value BLOB NOT NULL)")

    def close(self):
        self.db.close()

    def vectors(self, texts, deadline=None):
        if not self.guard.acquire(timeout=max(0, deadline - monotonic()) if deadline is not None else -1):
            raise TimeoutError("Embedding deadline reached.")
        try:
            return self._vectors(texts, deadline)
        finally:
            self.guard.release()

    def _vectors(self, texts, deadline):
        import numpy as np
        import onnxruntime as ort

        keys = [sha256(text.encode()).digest() for text in texts]
        known = {}
        missing = {}
        for key, text in zip(keys, texts, strict=True):
            if key in known or key in missing:
                continue
            row = self.db.execute("SELECT value FROM vectors WHERE id=?", (key,)).fetchone()
            if row:
                known[key] = np.frombuffer(row[0], dtype="<f4")
            else:
                missing[key] = text
        entries = sorted(missing.items(), key=lambda item: len(item[1]))
        for start in range(0, len(entries), 16):
            if deadline is not None and monotonic() >= deadline:
                raise TimeoutError("Embedding deadline reached.")
            batch = entries[start : start + 16]
            tokens = self.tokenizer.encode_batch([text for _, text in batch])
            inputs = {
                "input_ids": np.array([item.ids for item in tokens], dtype=np.int64),
                "attention_mask": np.array([item.attention_mask for item in tokens], dtype=np.int64),
            }
            options = ort.RunOptions()
            timer = None
            if deadline is not None:
                timer = Timer(max(0, deadline - monotonic()), setattr, args=(options, "terminate", True))
                timer.start()
            try:
                hidden = self.session.run([self.output_name], inputs, options)[0]
            except Exception:
                if deadline is not None and monotonic() >= deadline:
                    raise TimeoutError("Embedding deadline reached.") from None
                raise
            finally:
                if timer:
                    timer.cancel()
            dense = hidden[:, 0] if hidden.ndim == 3 else hidden
            dense = (dense / np.maximum(np.linalg.norm(dense, axis=1, keepdims=True), 1e-10)).astype("<f4")
            with self.db:
                for (key, _), vector in zip(batch, dense, strict=True):
                    self.db.execute("INSERT OR IGNORE INTO vectors VALUES (?, ?)", (key, vector.tobytes()))
                    known[key] = vector
        return np.stack([known[key] for key in keys])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    prepare_assets(parser.parse_args().model_dir)

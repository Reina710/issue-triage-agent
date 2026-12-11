"""Local, pinned passage reranker for pairs of historical issue reports."""

from hashlib import file_digest
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Timer
from time import monotonic
from urllib.request import urlopen

import numpy as np

from m2_search import check_time

MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"
REVISION = "e746e4abf0750f080e1e996a20dfcb32482661f2"
ASSETS = {
    "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
    "onnx/model_quantized.onnx": "e9d8ebf845c413e981c175bfe49a3bfa9b3dcce2a3ba54875ee5df5a58639fbe",
}


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def prepare(folder):
    folder.mkdir(parents=True, exist_ok=True)
    for name, sha in ASSETS.items():
        dest = folder / Path(name).name
        if dest.is_file() and digest(dest) == sha:
            continue
        with NamedTemporaryFile(dir=folder, delete=False) as temp:
            tmp = Path(temp.name)
        try:
            with urlopen(
                f"https://huggingface.co/{MODEL}/resolve/{REVISION}/{name}", timeout=50
            ) as inp:
                with tmp.open("wb") as out:
                    while chunk := inp.read(1024 * 1024):
                        out.write(chunk)
            if digest(tmp) != sha:
                raise ValueError("Unexpected reranker asset digest.")
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)


class PairEncoder:
    def __init__(self, folder):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        if any(digest(folder / Path(name).name) != sha for name, sha in ASSETS.items()):
            raise ValueError("Unexpected reranker asset digest.")
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=160)
        self.tokenizer.enable_padding()
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 4
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(folder / "model_quantized.onnx"),
            opts,
            providers=["CPUExecutionProvider"],
        )
        self.inputs = {i.name for i in self.session.get_inputs()}

    def scores(self, query, documents, deadline):
        import onnxruntime as ort

        scores = []
        for i in range(0, len(documents), 8):
            check_time(deadline)
            batch = self.tokenizer.encode_batch(
                [(query, d) for d in documents[i : i + 8]]
            )
            data = {
                name: np.asarray([getattr(x, attr) for x in batch], dtype=np.int64)
                for name, attr in (
                    ("input_ids", "ids"),
                    ("token_type_ids", "type_ids"),
                    ("attention_mask", "attention_mask"),
                )
                if name in self.inputs
            }
            run = ort.RunOptions()
            timer = Timer(
                max(0, deadline - monotonic()), setattr, args=(run, "terminate", True)
            )
            timer.start()
            try:
                scores.extend(self.session.run(None, data, run)[0].reshape(-1).tolist())
            except Exception:
                check_time(deadline)
                raise
            finally:
                timer.cancel()
        return scores


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", required=True, type=Path)
    prepare(parser.parse_args().model_dir)

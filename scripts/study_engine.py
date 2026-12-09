"""Run isolated, resumable study cases against one shared, atomically metered provider."""

import json
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from hashlib import sha256
from pathlib import Path
from time import monotonic

from m1_probe import load
from m2_tools import TOOLS, Tools, canonical
from m3_agent import Replay, Runner
from m3_bailian import BudgetLimit
from m3_pilot import checksum
from m4_baselines import run_baseline
from study_transport import UnavailableResponse

ROOT = Path(__file__).resolve().parents[1]
MAIN = ("Agent", "B0", "B1", "B2")
ABLATIONS = ("no_code", "no_self_check", "steps4", "steps12")


class StudyHalted(RuntimeError):
    pass


class StudyClient:
    def __init__(self, client, stop):
        self.client, self.stop = client, stop

    def call(self, *args):
        if self.stop.is_set():
            raise StudyHalted("The batch was stopped.")
        try:
            return self.client.call(*args)
        except UnavailableResponse:
            raise
        except BudgetLimit as error:
            self.stop.set()
            raise StudyHalted("Cumulative experiment budget reached.") from error
        except BaseException:
            self.stop.set()
            raise


def source_hashes():
    names = [
        "m1_gold.py",
        "m1_probe.py",
        "model_identity.py",
        "m4_baselines.py",
        "study_engine.py",
        "pilot_compat.py",
        "study_transport.py",
        "transport_accounting.py",
        "delivery.py",
    ]
    paths = [ROOT / "scripts" / n for n in names]
    paths += sorted((ROOT / "scripts").glob("m2_*.py")) + sorted((ROOT / "scripts").glob("m3_*.py"))
    return {p.name: checksum(p) for p in paths}


def study_lock(folder, contract):
    folder.mkdir(parents=True, exist_ok=True)
    tag = sha256(canonical(contract)).hexdigest()
    path = folder / "run-contract.json"
    if path.exists():
        old = load(path)
        if old["hash"] != tag or old["contract"] != contract:
            raise ValueError("Existing study outputs use a different frozen protocol or dataset.")
    else:
        with path.open("x", encoding="utf8") as stream:
            json.dump({"hash": tag, "contract": contract}, stream, sort_keys=True)
    return tag


def one_case(folder, namespace, variant, key, initial, repository, as_of, config, client, mapping, prior=None):
    out = folder / variant / (key.replace("/", "_") + ".json")
    run = f"{namespace}/{variant}/{key}"
    if out.exists():
        if load(out)["study_run"] != run:
            raise ValueError("Unexpected study result identity.")
        return
    if prior:
        result = {**load(prior[0]), "billed_run": prior[1], "reused_pilot": True}
    else:
        started = monotonic()
        try:
            result = measure(folder, run, variant, initial, Tools(repository, as_of), config, client, mapping)
        except UnavailableResponse as cause:
            result = client.client.abstention(run, started, cause)
        result["billed_run"] = run
    Replay.write(out, canonical({"study_run": run, **result}))


def measure(folder, run, variant, initial, tools, config, client, mapping):
    if variant in ("B0", "B1", "B2"):
        result = run_baseline(
            variant,
            run,
            initial,
            tools,
            config["model"],
            client,
            config["runner"],
            folder / "replay",
            mapping,
        )
    else:
        settings = dict(config["runner"])
        if variant in {"steps4", "steps12"}:
            settings["max_steps"] = int(variant[5:])
        names = [name for name in TOOLS if not (name == "search_code" and variant == "no_code")]
        runner = Runner(config["model"], client, settings, folder / "replay")
        result = runner.run(run, tools, initial, enabled=names, self_check=variant != "no_self_check")
    return result


def run_jobs(jobs, workers, stop):
    if not 1 <= workers <= 12:
        raise ValueError("Choose between one and twelve local workers.")
    jobs = iter(jobs)
    pending = {}
    completed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:

        def fill():
            while len(pending) < workers and not stop.is_set():
                job = next(jobs, None)
                if job is None:
                    break
                pending[pool.submit(one_case, *job)] = (job[2], job[3])

        fill()
        try:
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    name = pending.pop(future)
                    try:
                        future.result()
                    except Exception as error:
                        error.add_note(f"Study case {name[0]} {name[1]}")
                        raise
                    completed += 1
                if completed % 50 < len(done):
                    print(f"Verified {completed} cases in this repository.", flush=True)
                fill()
        except BaseException:
            stop.set()
            for future in pending:
                future.cancel()
            raise
    return completed

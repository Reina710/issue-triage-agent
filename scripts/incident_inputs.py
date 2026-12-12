"""Materialize the unchanged top five and verified opening text for a second-stage incident judge."""

import argparse
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from time import monotonic

from automatic_study import read_cases
from duplicate_pair_study import group_data, route_candidates
from duplicate_pairs import QuestionEncoder, pair_features
from history_routes import EarlierLinks
from m1_github import write_json
from m1_probe import load
from m2_embeddings import Encoder
from m2_search import IssueIndex
from m2_tools import canonical
from m3_pilot import checksum
from m8_data import input_text, read_rows
from m8_reference import case_path
from pair_encoder import PairEncoder
from similar_reports import ReportIndex
from study_engine import ROOT


def fresh_rows(folder):
    source = load(folder / "fresh.json")
    if sha256(canonical(source["rows"])).hexdigest() != source["sha256"]:
        raise ValueError("Fresh cohort changed.")
    return source["rows"]


def histories(data):
    for repo, expected in load(ROOT / "configs/similar-reports.json")[
        "frozen_histories"
    ].items():
        path = data / "m2/histories" / (repo.replace("/", "_") + ".jsonl")
        if checksum(path) != expected:
            raise ValueError("History digest differs.")
        yield repo, {r["number"]: r for r in read_rows(path)}


def fresh_ranks(data, order_check=False):
    folder = data / ("incident-judge/order-check" if order_check else "incident-judge")
    rows = fresh_rows(folder)
    baseline = load(ROOT / "configs/similar-reports.json")["weights"]
    active = load(ROOT / "configs/history-ranking.json")["weights"]
    with closing(Encoder(data / "m2/bge")) as encoder:
        rerank = PairEncoder(data / "m2/issue-reranker")
        old_judge = (
            None if order_check else QuestionEncoder(data / "m2/duplicate-verifier")
        )
        for repo, history in histories(data):
            issues = IssueIndex(list(history.values()), encoder)
            body = ReportIndex(issues.rows)
            graph = EarlierLinks(issues.rows, repo)
            for row in rows:
                owner, n = row["id"].split("#")
                if owner != repo:
                    continue
                key, when, n = row["id"], row["as_of"], int(n)
                dest = case_path(folder, "fresh-ranks", key)
                text = input_text(row["opening"])
                fingerprint = sha256(
                    canonical([key, when, text, baseline, active])
                ).hexdigest()
                if dest.exists():
                    if load(dest)["fingerprint"] != fingerprint:
                        raise ValueError("Saved retrieval changed.")
                    continue
                if history[n]["created"] != when or row["opening"]["when"] != when:
                    raise ValueError("Opening mismatch.")
                t = monotonic()
                rank = route_candidates(
                    issues,
                    body,
                    graph,
                    rerank,
                    repo,
                    n,
                    when,
                    text,
                    [],
                    baseline,
                    active,
                    t + 70,
                )
                if order_check:
                    pairs = [{"issue": p["issue"]} for p in rank]
                else:
                    pairs = pair_features(
                        old_judge, history, repo, n, when, text, rank, active, t + 90
                    )
                write_json(
                    dest,
                    {
                        "id": key,
                        "fingerprint": fingerprint,
                        "when": when,
                        "pairs": pairs,
                        "retrieval_seconds": round(monotonic() - t, 4),
                    },
                )
            print(repo, "independent top-five receipts complete", flush=True)


def evaluation_digest(cases):
    # Commit the comparison population and candidate order without inspecting its verdicts.
    population = [
        (
            key,
            c["phase"],
            c["when"],
            c["gold"],
            c["negative"],
            c["pairs"],
            c["auto"],
            c["eligible"],
            c["initial"],
        )
        for key, c in sorted(cases.items())
    ]
    return sha256(canonical(population)).hexdigest()


def samples(data, phases):
    selected = {}
    known = set(phases) - {"fresh", "order_check"}
    if known:
        groups, _ = read_cases(data, known)
        _, initial, _ = group_data(data, True)
        for phase, rows in groups.items():
            for r in rows:
                selected[r["id"]] = {
                    **r,
                    "phase": phase,
                    "initial": initial.get(r["id"]),
                }
    for phase in sorted(phases & {"fresh", "order_check"}):
        folder = data / (
            "incident-judge/order-check" if phase == "order_check" else "incident-judge"
        )
        for r in fresh_rows(folder):
            k = r["id"]
            ranking = load(case_path(folder, "fresh-ranks", k))
            if k in selected or ranking["id"] != k or ranking["when"] != r["as_of"]:
                raise ValueError("Missing fresh retrieval.")
            selected[k] = {
                "id": k,
                "phase": phase,
                "when": r["as_of"],
                "initial": input_text(r["opening"]),
                "gold": r["gold"],
                "negative": not r["gold"],
                "auto": [],
                "eligible": True,
                "pairs": ranking["pairs"],
                "receipt": r["evidence"],
            }
    return selected


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--order-check", action="store_true")
    a = p.parse_args()
    fresh_ranks(a.data, a.order_check)

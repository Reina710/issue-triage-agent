"""Build time-scoped, content-hashed verification features. Labels enter ranking only in the early training arm."""

import argparse
from collections import Counter
from contextlib import ExitStack, closing
from hashlib import sha256
from pathlib import Path
from time import monotonic

from automatic_history import registered_ids
from duplicate_pairs import QuestionEncoder, pair_features
from history_route_study import paths
from history_routes import EarlierLinks, extract, ranked
from m1_github import write_json
from m1_probe import load
from m2_embeddings import Encoder
from m2_search import IssueIndex
from m2_tools import canonical
from m3_agent import check_finish, evidence_from
from m3_pilot import checksum
from m8_data import input_text, read_rows
from m8_reference import case_path
from pair_encoder import PairEncoder
from similar_reports import ReportIndex, rank_reports
from similar_study import members
from study_engine import ROOT, study_lock
from study_report import at_deadline
from triage_candidates import eligible, verified_actions


def group_data(data, extended):
    m = paths(argparse.Namespace(data=data))
    _, initial, old, _, _ = members(m)
    cases = {
        k: {"phase": p, "when": t, "gold": g, "negative": neg}
        for k, (p, t, g, neg) in old.items()
    }
    counts = {}
    if not extended:
        return cases, initial, counts
    directory = data / "duplicate-decision"
    samples = {}
    for phase in ("early", "new_audit"):
        info = load(directory / (phase + ".json"))
        if sha256(canonical(info["rows"])).hexdigest() != info["sha256"]:
            raise ValueError("Sampling receipt differs.")
        samples[phase] = info["rows"]
    used = registered_ids(data)
    parent = {}

    def root(k):
        parent.setdefault(k, k)
        while k != parent[k]:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for rows in samples.values():
        for r in rows:
            if r["gold"]:
                other = r["id"].split("#")[0] + "#" + str(r["gold"])
                parent[root(r["id"])] = root(other)
    excluded = {root(k) for k in used}
    audit_groups = {root(r["id"]) for r in samples["new_audit"]}
    for phase, rows in samples.items():
        skipped = 0
        for r in rows:
            k = r["id"]
            if root(k) in excluded or (phase == "early" and root(k) in audit_groups):
                skipped += 1
                continue
            if k in cases or r["known_at"] >= (
                "2023-01-01" if phase == "early" else "2026-10-18"
            ):
                raise ValueError("Unexpected cohort overlap or later label.")
            cases[k] = {
                "phase": phase,
                "when": r["as_of"],
                "gold": r["gold"],
                "negative": not r["gold"],
            }
        counts[phase] = {"collected": len(rows), "overlap_removed": skipped}
    ids = set(load(data / "m1/manifests/dev.json"))
    text = load(data / "m1/inputs/dev.json")
    records = {
        f"{r['repo']}#{r['number']}": r for r in load(data / "m1/records/dev.json")
    }
    for k in sorted(ids - cases.keys()):
        r = records[k]
        if r.get("duplicate_gold"):
            raise ValueError(
                "A known development positive is missing from the original panels."
            )
        neg = not r["duplicate_ambiguous"] and r["label_gold"] != "duplicate"
        cases[k] = {
            "phase": "remaining",
            "when": r["created_at"],
            "gold": None,
            "negative": neg,
        }
        initial[k] = input_text(text[k])
    return cases, initial, counts


def route_candidates(
    issues,
    body,
    graph,
    passage_encoder,
    repo,
    n,
    when,
    initial,
    actions,
    baseline,
    active,
    deadline,
):
    pool = rank_reports(body, issues, repo, n, when, initial, actions, deadline)
    scored = extract(
        issues, graph, passage_encoder, n, when, initial, pool, baseline, deadline
    )
    return ranked(scored, active)[:5]


def features_tag(data):
    return study_lock(
        data / "duplicate-decision/features",
        {
            "protocol": checksum(ROOT / "docs/automatic-duplicate-method.md"),
            "features": checksum(ROOT / "scripts/duplicate_pairs.py"),
            "route": checksum(ROOT / "configs/history-ranking.json"),
            "original": checksum(ROOT / "configs/similar-reports.json"),
            "frozen_histories": load(ROOT / "configs/similar-reports.json")[
                "frozen_histories"
            ],
        },
    )


def archived(data, key, repo, when):
    path = case_path(data / "m5", "Agent", key)
    raw = at_deadline(load(path), 120)
    store = (data / ("m3-retest" if raw.get("reused_pilot") else "m5")) / "replay"
    actions = verified_actions(raw, store, repo, when)
    refs = {
        r: v
        for _, x in actions
        for r, v in evidence_from({"ok": True, "data": x}).items()
    }
    clean, err, removed = check_finish(
        {"as_of": when, **raw["answer"]}, refs, when, repo
    )
    return (
        actions,
        [r["issue"] for r in raw["answer"]["duplicates"]],
        (eligible(raw) and clean == raw["answer"] and not (err or removed)),
        checksum(path),
    )


def collect(data, extended):
    cases, inputs, _ = group_data(data, extended)
    folder = data / "duplicate-decision/features"
    tag = features_tag(data)
    previous = load(ROOT / "configs/similar-reports.json")
    active = load(ROOT / "configs/history-ranking.json")
    model = QuestionEncoder(data / "m2/duplicate-verifier")
    with ExitStack() as stack:
        if extended:
            encoder = stack.enter_context(closing(Encoder(data / "m2/bge")))
            reranker = PairEncoder(data / "m2/issue-reranker")
        for repo, expected in previous["frozen_histories"].items():
            path = data / "m2/histories" / (repo.replace("/", "_") + ".jsonl")
            if checksum(path) != expected:
                raise ValueError("Frozen history differs.")
            history = {r["number"]: r for r in read_rows(path)}
            if extended:
                issues = IssueIndex(list(history.values()), encoder)
                body = ReportIndex(issues.rows)
                graph = EarlierLinks(issues.rows, repo)
            count = 0
            for key, s in sorted(cases.items()):
                owner, num = key.split("#")
                n = int(num)
                phase, when = s["phase"], s["when"]
                if owner != repo or extended != (
                    phase in {"early", "new_audit", "remaining"}
                ):
                    continue
                dest = case_path(folder, phase, key)
                if dest.exists():
                    cached = load(dest)
                    if cached["contract"] != tag or cached["when"] != when:
                        raise ValueError("Different saved pair contract.")
                    continue
                row = history[n]
                if row["created"] != when:
                    raise ValueError("Query identity differs.")
                text = inputs.get(key)
                if text is None:
                    if row["body_since"] != when:
                        raise ValueError("Opening body is unavailable.")
                    text = input_text(
                        {"title": row["titles"][0][1], "body": row["body"]}
                    )
                start = monotonic()
                auto = []
                clean = True
                if not extended:
                    src = case_path(data / "retrieval-depth/duplicates", phase, key)
                    basefile = case_path(data / "similar-reports/rankings", phase, key)
                    saved, base = load(src), load(basefile)
                    if (
                        saved["baseline"] != checksum(basefile)
                        or saved["contract"] != active["study_contract"]
                        or base["id"] != key
                    ):
                        raise ValueError("Previous retrieval receipts differ.")
                    picks = ranked(saved["rows"], active["weights"])[:5]
                    auto, clean, origin = base["auto"], base["eligible"], checksum(src)
                else:
                    actions = []
                    origin = expected
                    if phase == "remaining":
                        actions, auto, clean, origin = archived(data, key, repo, when)
                    picks = route_candidates(
                        issues,
                        body,
                        graph,
                        reranker,
                        repo,
                        n,
                        when,
                        text,
                        actions,
                        previous["weights"],
                        active["weights"],
                        start + 70,
                    )
                judge_start = monotonic()
                pairs = pair_features(
                    model,
                    history,
                    repo,
                    n,
                    when,
                    text,
                    picks,
                    active["weights"],
                    judge_start + 30,
                )
                extra = []
                if (
                    phase == "early"
                    and s["gold"]
                    and s["gold"] not in {r["issue"] for r in pairs}
                ):
                    extra = pair_features(
                        model,
                        history,
                        repo,
                        n,
                        when,
                        text,
                        [{"issue": s["gold"]}],
                        active["weights"],
                        monotonic() + 20,
                    )
                write_json(
                    dest,
                    {
                        "id": key,
                        "when": when,
                        "contract": tag,
                        "origin": origin,
                        "auto": auto,
                        "eligible": clean,
                        "pairs": pairs,
                        "training_only": extra,
                        "judge_seconds": round(monotonic() - judge_start, 5),
                    },
                )
                count += 1
                if count % 80 == 0:
                    print(phase, repo, count, "stored", flush=True)
            print(repo, "complete", count, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=["existing", "new"])
    p.add_argument("--data", type=Path, required=True)
    a = p.parse_args()
    collect(a.data, a.phase == "new")

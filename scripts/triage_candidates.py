"""Rank same-issue, same-snapshot tool evidence after a valid hardened Agent response."""

from collections import defaultdict
from hashlib import sha256
import json
from pathlib import PurePosixPath
import re
from time import monotonic

from delivery import bounded_evidence
from m1_gold import is_source
from m2_search import terms
from m2_snapshot import safe_path
from m2_tools import canonical
from m3_agent import check_finish, conservative, draft_issues, evidence_from
from m4_baselines import search_query

# Chosen on the disjoint development tuning panel by calibrate_duplicate_evidence.py.
DUPLICATE_ADD = 2.3
DUPLICATE_KEEP = 1.15
STOP = set("the a an of to in on all for with and or is not does using from that when should would can "
           "support feature request error issue bug add fix after before have this update".split())
IDENT = re.compile(r"\b[A-Za-z_$][A-Za-z0-9_$]{2,64}\b")
CODE_NAME = re.compile(r"[a-z][A-Z]|[a-zA-Z]_[a-zA-Z]")


def verified_object(store, digest, repo, as_of):
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid evidence identifier.")
    data = (store / "objects" / digest).read_bytes()
    if sha256(data).hexdigest() != digest:
        raise ValueError("Evidence object differs.")
    obj = json.loads(data)
    if obj.get("ok") and (obj["repo"], obj["as_of"]) != (repo, as_of):
        raise ValueError("Evidence scope differs.")
    return obj


def verified_actions(raw, store, repo, as_of):
    actions = []
    seen = set()
    for turn in raw["trace"]:
        for action in turn["tools"]:
            digest = action.get("result_sha256")
            key = (action["name"], digest)
            if digest and key not in seen:
                obj = verified_object(store, digest, repo, as_of)
                if obj.get("ok"):
                    actions.append((action["name"], obj["data"]))
                seen.add(key)
    return actions


def title_words(text, repo):
    return {t for t in terms(text) if len(t) > 2} - STOP - set(terms(repo))


def code_queries(initial):
    title, body = initial["title"][:500], initial["body"][:3600]
    result = []
    for span in (title, body):
        quoted = re.findall(r"(?<!\x60)\x60([A-Za-z_$][\w.$]{2,80})\x60(?!\x60)", span)
        names = [v.rsplit(".", 1)[-1] for v in quoted] + [v for v in IDENT.findall(span) if CODE_NAME.search(v)]
        for name in names:
            if 3 <= len(name) <= 65 and name not in result and name.casefold() not in STOP:
                result.append(name)
                if len(result) == 2:
                    return result
    return result


def file_candidates(actions, initial, repo):
    title = title_words(initial["title"][:500], repo)
    source = (initial["title"][:500] + "\n" + initial["body"][:3600]).casefold()
    scores, best = defaultdict(float), {}
    for tool, data in actions:
        if tool not in {"search_code", "read_file"} or not re.fullmatch("[0-9a-f]{40}", data.get("commit", "")):
            continue
        seen_paths = set()
        for rank, hit in enumerate(data.get("hits", [data]), 1):
            path, ref = hit.get("path", ""), hit.get("ref", "")
            if not is_source(path) or path in seen_paths or not re.fullmatch(re.escape(path) + r":\d+-\d+", ref):
                continue
            safe_path(path)
            seen_paths.add(path)
            points = 4.0 if tool == "read_file" else (2.5 if hit.get("match") == "symbol" else 0.0) + 1 / rank
            path_words = set(re.findall(r"[a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", path).lower()))
            overlap = len(title & path_words)
            context = " ".join(hit.get("context", []))[:600]
            context_overlap = len(title & title_words(context, repo))
            direct = path.casefold() in source or PurePosixPath(path).name.casefold() in source
            strength = points + min(overlap, 2) + 0.25 * min(context_overlap, 3) + 4 * direct
            scores[path] += points
            if path not in best or strength > best[path][0]:
                best[path] = strength, ref
    ranked = sorted(best, key=lambda p: (-(best[p][0] + min(scores[p], 5) / 2), p))
    return [
        {"path": p, "evidence": best[p][1]} for p in ranked
        if best[p][0] + min(scores[p], 5) / 2 >= 2.2
    ][:2]


def duplicate_scores(actions, title_result, initial, repo, current, as_of):
    old = {}
    read = set()
    ranks = {}
    for tool, data in [*actions, ("title_search", title_result)]:
        if tool not in {"read_issue", "search_issues", "title_search"}:
            continue
        for hit in data.get("hits", [data] if tool == "read_issue" else []):
            n = hit.get("issue")
            if (type(n) is not int or n <= 0 or n == current or hit.get("ref") != f"issue#{n}"
                    or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", hit.get("created_at", ""))
                    or hit["created_at"] >= as_of):
                continue
            description = " ".join((hit["title"], (hit.get("body") or hit.get("summary") or "")[:500]))
            old.setdefault(n, [hit["title"], set()])[1].update(v.casefold() for v in IDENT.findall(description))
            if tool == "read_issue":
                read.add(n)
            elif tool == "title_search":
                ranks[n] = hit.get("ranks", {})
    words = title_words(initial["title"][:500], repo)
    mentioned = {n for owner, n in draft_issues(initial["title"][:500] + "\n" + initial["body"][:3600])
                 if not owner or owner == repo.casefold()}
    symbols = {v.casefold() for v in code_queries(initial)}
    scored = []
    for n, (title, identifiers) in old.items():
        other = title_words(title, repo)
        common = len(words & other)
        corroborated = bool(symbols & identifiers)
        if common < 2 and not (common and (corroborated or n in mentioned and n in read)):
            continue
        r = ranks.get(n, {})
        overlap = common / len(words | other)
        agree = bool(r) and r.get("dense_rank") in (1, 2) and r.get("bm25_rank") in (1, 2)
        cosine = max(0.0, (r.get("cosine", 0) - 0.55) / 0.45)
        score = (2 * overlap + 0.4 * agree + 0.5 * cosine + 0.25 * (n in read)
                 + (n in mentioned) + 0.35 * corroborated)
        scored.append((score, n))
    return sorted(scored, key=lambda v: (-v[0], v[1]))


def select_duplicates(original, label, ranked, add_min, keep_min):
    scores = {n: s for s, n in ranked}
    kept = [item for item in original if scores.get(item["issue"], 0.0) >= keep_min]
    if label == "duplicate" and original and not kept:
        kept = original[:1]
    if ranked:
        score, n = ranked[0]
        margin = score - ranked[1][0] if len(ranked) > 1 else score
        if score >= add_min and margin >= 0.25 and all(item["issue"] != n for item in kept):
            kept = [*kept, {"issue": n, "evidence": f"issue#{n}"}]
    return kept[:5]


def eligible(raw):
    trace = raw["trace"]
    if raw.get("case_status") or raw["elapsed_seconds"] is None or raw["answer"] == conservative() or not trace:
        return False
    last = trace[-1]
    return (last["decision"] == "finalized" and len(last["tools"]) == 1
            and last["tools"][0]["name"] == "finish" and not last["tools"][0].get("issues"))


def enhance(raw, original_store, extra_replay, toolbox, initial, current, end, *, rank_files=True, rank_duplicates=True):
    """Share the Agent answer, budgets and evidence. Stop optional local work at the original deadline."""
    end = min(end - 0.25, monotonic() + 6.0)
    if not eligible(raw) or monotonic() >= end:
        return raw
    repo, when = toolbox.repository.repo, toolbox.as_of
    actions = verified_actions(raw, original_store, repo, when)
    searches = []

    def lookup(name, query, limit):
        args = {"as_of": when, "query": query, "limit": limit}
        started = monotonic()
        if started >= end:
            return {}
        obj, digest = extra_replay.tool(name, args, toolbox, min(end, started + 3))
        if obj.get("ok") and (obj["repo"], obj["as_of"]) != (repo, when):
            raise ValueError("Supplemental historical scope differs.")
        searches.append({
            "name": name, "args_sha256": sha256(canonical(args)).hexdigest(), "result_sha256": digest,
            "refs": list(evidence_from(obj)), "error": obj.get("error", {}).get("code"),
            "seconds": round(monotonic() - started, 4),
        })
        if obj.get("ok"):
            actions.append((name, obj["data"]))
            return obj["data"]
        return {}

    answer = raw["answer"]
    files = list(answer["files"])
    if rank_files and not files:
        candidates = file_candidates(actions, initial, repo)
        if not candidates:
            for query in code_queries(initial):
                lookup("search_code", query, 8)
                candidates = file_candidates(actions, initial, repo)
                if candidates or monotonic() >= end:
                    break
        files = candidates
    duplicates = list(answer["duplicates"])
    if rank_duplicates and monotonic() < end:
        result = lookup("search_issues", search_query(initial["title"][:500], initial["body"][:3600]), 5)
        if result:
            ranked = duplicate_scores(actions, result, initial, repo, current, when)
            duplicates = select_duplicates(duplicates, answer["label"], ranked, DUPLICATE_ADD, DUPLICATE_KEEP)
    if monotonic() >= end or (duplicates == answer["duplicates"] and files == answer["files"]):
        return {**raw, "candidate_searches": searches}
    refs = {ref: owner for _, data in actions for ref, owner in evidence_from({"ok": True, "data": data}).items()}
    additions = [item["evidence"] for item in duplicates + files]
    rejected = {i["evidence"] for i in answer["duplicates"]} - set(additions)
    updated, _ = bounded_evidence({
        **answer, "files": files, "duplicates": duplicates,
        "evidence_refs": list(dict.fromkeys(additions + [r for r in answer["evidence_refs"] if r not in rejected])),
        "reply_draft": "Please review the available evidence before confirming the triage." if rejected else answer["reply_draft"],
    })
    clean, problems, removed = check_finish({"as_of": when, **updated}, refs, when, repo)
    if problems or removed:
        raise ValueError("Supplemental triage did not pass the existing evidence validator.")
    return {**raw, "answer": clean, "candidate_searches": searches}

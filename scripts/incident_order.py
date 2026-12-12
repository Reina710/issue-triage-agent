"""Rerank the same five historical reports for manual comparison only."""


def rerank(rows, vote):
    first = vote.get("issue")
    if (
        not first
        or not vote.get("valid")
        or vote["grade"] < 2
        or vote["conflict"] != "none"
    ):
        return rows
    for i, row in enumerate(rows[:5]):
        if row["issue"] == first:
            return [row, *rows[:i], *rows[i + 1 :]]
    return rows

"""Count an unavailable provider response as an operational abstention under its full fee ceiling."""

from time import monotonic
from urllib.error import HTTPError, URLError

from m3_agent import conservative
from m3_bailian import Bailian, _accounting
from transport_accounting import archive_timeout


class UnavailableResponse(Exception):
    pass


class StudyBailian(Bailian):
    def complete(self, run, turn, payload, timeout, bound, reserve):
        try:
            return super().complete(run, turn, payload, timeout, bound, reserve)
        except (TimeoutError, ConnectionError, URLError) as error:
            if isinstance(error, HTTPError) and error.code not in (500, 502, 503, 504):
                raise
            if (
                isinstance(error, URLError)
                and not isinstance(error, HTTPError)
                and not isinstance(error.reason, (TimeoutError, ConnectionError))
            ):
                raise
            cause = type(error).__name__ + (f" HTTP {error.code}" if isinstance(error, HTTPError) else "")
            with _accounting:
                archive_timeout(self.db, run, turn, cause)
            raise UnavailableResponse(cause) from error

    def abstention(self, run, started, cause):
        import json

        with _accounting:
            confirmed = self.db.execute(
                "SELECT usage_json,cny_ceiling FROM agent_calls WHERE run=? AND state='done'", (run,)
            ).fetchall()
        usage = [json.loads(r[0]) for r in confirmed]
        return {
            "case_status": "transport_abstention",
            "transport_error": str(cause),
            "answer": conservative(),
            "rounds": len(confirmed),
            "trace": [],
            "prior_tool_count_available": False,
            "tokens": sum(u["prompt_tokens"] + u["completion_tokens"] for u in usage),
            "cny_ceiling": round(sum(r[1] for r in confirmed), 9),
            "ungrounded": 0,
            "elapsed_seconds": round(monotonic() - started, 3),
            "budget_exhausted": isinstance(cause.__cause__, TimeoutError),
        }

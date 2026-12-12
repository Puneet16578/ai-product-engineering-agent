"""Azure adapter safeguards, tested without network or credits."""
import json

import pytest

from app.llm import AzureLLM, ClaudeLLM

TODAY = "2026-12-12"


@pytest.mark.parametrize("key,value,text,ok", [
    ("date", "2026-12-12", "The collection dashboard is showing incorrect numbers.", False),   # invented "today"
    ("date", "2026-12-11", "It's for 11 Dec.", True),
    ("date", "2026-12-11", "yesterday's total is off", True),
    ("direction", "incorrect", "numbers are incorrect", False),                                 # not a direction
    ("direction", "lower", "38 thousand less", True),
    ("expected_source", "dashboard", "the dashboard is wrong", False),                          # inferred, not named
    ("expected_source", "bank statement", "less than the bank statement says", True),
    ("team", "team_b", "agents in team B", True),
    ("team", "team_a", "agents in team B", False),
    ("symptom", "page shows error 404", "the link opens a page that shows error 404", True),
    ("symptom", "server crashed due to memory leak", "links are not opening", False),           # speculation
])
def test_llm_facts_must_be_grounded_in_the_message(key, value, text, ok):
    assert ClaudeLLM._grounded(key, value, text, TODAY) is ok


def test_strict_schema_makes_optional_fields_nullable():
    s = AzureLLM._strict({"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
                          "required": ["a"]})
    assert s["required"] == ["a", "b"] and s["additionalProperties"] is False
    assert s["properties"]["a"]["type"] == "string" and s["properties"]["b"]["type"] == ["string", "null"]


def test_strict_schema_recurses_into_arrays():
    s = AzureLLM._strict({"type": "object", "required": ["tags"], "properties": {"tags": {"type": "array", "items": {
        "type": "object", "required": ["x"], "properties": {"x": {"type": "integer"}, "y": {"type": "string"}}}}}})
    item = s["properties"]["tags"]["items"]
    assert item["required"] == ["x", "y"] and item["properties"]["y"]["type"] == ["string", "null"]


class FakeResp:
    status_code = 200

    def __init__(self, content):
        self._c = content

    def json(self):
        return {"choices": [{"message": {"content": json.dumps(self._c)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 100}}


class FakeHTTP:
    def __init__(self, content):
        self.calls, self.content = [], content

    def post(self, url, json=None, headers=None):
        self.calls.append((url, json, headers))
        return FakeResp(self.content)


def azure(platform, content, budget=1.0):
    platform.settings.azure_endpoint = "https://example.invalid"
    platform.settings.llm_budget_usd = budget
    llm = AzureLLM.__new__(AzureLLM)        # skip __init__: no CLI sign-in in tests
    llm.settings, llm.store, llm.key = platform.settings, platform.store, "test-key"
    llm.http = FakeHTTP(content)
    from app.llm import OfflineReasoner
    llm.offline = OfflineReasoner()
    return llm


def test_call_shape_caps_tokens_and_logs_cost(platform):
    llm = azure(platform, {"question": "Which date?"})
    assert llm.phrase_question("C1", "q", "{}") == "Which date?"
    url, body, headers = llm.http.calls[0]
    assert url.endswith("/openai/v1/chat/completions") and headers == {"api-key": "test-key"}
    assert body["max_completion_tokens"] == AzureLLM.MAX_TOKENS["phrase_question"]
    assert body["response_format"]["json_schema"]["strict"] is True
    assert "reasoning_effort" not in body                       # gpt-4.1-mini is not a reasoning model
    row = platform.store.one("SELECT ok, cost_usd FROM llm_calls")
    assert row["ok"] == 1 and row["cost_usd"] > 0


def test_budget_cap_stops_calls_and_falls_back(platform):
    llm = azure(platform, {"question": "Which date?"}, budget=0.0)
    assert llm.phrase_question("C1", "original question", "{}") == "original question"   # offline fallback
    assert llm.http.calls == []                                                         # nothing was sent
    assert "budget" in platform.store.one("SELECT error FROM llm_calls")["error"]


def test_invented_facts_are_dropped_from_extraction(platform):
    llm = azure(platform, {"date": "2026-12-12", "direction": "incorrect", "expected_source": "dashboard",
                           "team": None, "time": None, "since": None, "symptom": None})
    f = llm.extract_facts("The collection dashboard is showing incorrect numbers.", TODAY, "C1")
    assert not {"date", "direction", "expected_source"} & set(f)


def test_extraction_skips_the_call_for_dont_know(platform):
    llm = azure(platform, {})
    llm.extract_facts("I don't know", TODAY, "C1")
    assert llm.http.calls == []


# ---- patch proposals are checked before they cost a fix attempt -------------------------------
SRC = "def f(x):\n    return x[:10]\n"
GOOD_TEST = "from collections_app import dashboard\n\n\ndef test_x():\n    assert True\n"


def test_well_formed_patch_passes():
    from app.llm import patch_problems
    assert patch_problems(SRC, {"hypothesis": "Use the IST date.", "old": "    return x[:10]",
                                "new": "    return x[:7]", "repro_test": GOOD_TEST}) == []


def test_placeholder_patch_seen_live_is_rejected():
    from app.llm import patch_problems
    probs = patch_problems(SRC, {"hypothesis": "We must produce as reply separate sections...", "old": "..., ",
                                 "new": "... and a pytest file.", "repro_test": GOOD_TEST})
    assert any("exactly once" in x for x in probs)


def test_patch_that_breaks_syntax_or_has_no_test_is_rejected():
    from app.llm import patch_problems
    probs = patch_problems(SRC, {"hypothesis": "h", "old": "    return x[:10]", "new": "    return x[:10",
                                 "repro_test": "print('no tests here')"})
    assert any("not valid Python" in x for x in probs) and any("no test_" in x for x in probs)


def test_malformed_proposal_gets_one_free_re_ask(platform, monkeypatch):
    """The platform re-asks once with the problems listed, and only a valid proposal becomes a candidate."""
    from app import platform as plat
    calls = []
    good = {"hypothesis": "fix", "old": "    return ts[:10]",
            "new": "    return parse_ts(ts).astimezone(IST).date().isoformat()", "repro_test": GOOD_TEST}
    bad = {"hypothesis": "x", "old": "..., ", "new": "...", "repro_test": GOOD_TEST}

    class FakeLLM(plat.ClaudeLLM):
        def __init__(self):
            pass

        def propose_patch(self, cid, src, cause, failure):
            calls.append(failure)
            return bad if len(calls) == 1 else good
    platform.llm = FakeLLM()
    cid = platform.store.create_case("t", "priya", "requester", "team_a", plat._initial_state(), "intake")
    case = platform.store.get_case(cid)
    case["state"]["confirmed_cause"] = {"label": "tz"}
    from app.tools import workspace_prepare
    workspace_prepare(platform.settings, cid)
    cand, repro = platform._next_candidate(case, None, set())
    assert cand["edits"][0]["old"] == "    return ts[:10]" and len(calls) == 2
    assert "exactly once" in calls[1]                       # the re-ask carried the specific problem

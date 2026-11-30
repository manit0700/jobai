"""Pluggable LLM provider + budget limit. No test makes a real network call: httpx.post is replaced
by a recorder (or by a tripwire that fails the test) in every case."""
import json
import logging
import sys
import types

import httpx
import pytest

from jobai import budget, llm
from jobai import llm_providers as P
from jobai.config import load_config
from jobai.store import SqliteStore

REAL_TRY_JSON = llm.try_json            # captured at import, before conftest replaces it per test
FAKE_KEY = "sk-" + "test-FAKE-0123456789abcdefSECRET"       # key-shaped, built at run time so the file holds no token shape
ENV = ("JOBAI_LLM_PROVIDER", "JOBAI_LLM_MODEL", "JOBAI_LLM_BASE_URL", "JOBAI_BUDGET_LIMIT_USD",
       "GCP_PROJECT", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")


class Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("POST", "https://example.invalid/x")
            raise httpx.HTTPStatusError(f"boom {FAKE_KEY}", request=req,
                                        response=httpx.Response(self.status_code, request=req))

    def json(self):
        return self._data


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(P, "_credstore_get", lambda ref, cfg=None: None)      # never touch ~/.jobai
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("unexpected network call"))
    monkeypatch.setitem(sys.modules, "anthropic", None)                        # force the httpx path
    monkeypatch.setattr(llm, "try_json", REAL_TRY_JSON)


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "t.sqlite"))


@pytest.fixture
def cfg():
    return load_config()


def recorder(monkeypatch, reply):
    calls = []

    def post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers or {}})
        return Resp(reply)
    monkeypatch.setattr(httpx, "post", post)
    return calls


# --- selection -----------------------------------------------------------------------------------

def test_default_is_none_and_makes_no_network_call(st, cfg):
    assert P.provider_name(cfg) == "none"
    assert llm.try_json(st, cfg, "q", "s") is None
    assert not st.list_events()                                   # not a failure: nothing logged
    with pytest.raises(P.LLMDisabled):
        llm.generate(st, cfg, "q")


def test_vertex_is_selected_automatically_when_gcp_project_is_set(monkeypatch, st, cfg):
    monkeypatch.setenv("GCP_PROJECT", "some-project")
    assert P.provider_name(cfg) == "vertex"
    monkeypatch.setattr(llm, "_token", lambda: "tok")
    calls = recorder(monkeypatch, {"candidates": [{"content": {"parts": [{"text": '{"a": 1}'}]}}],
                                   "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 100}})
    assert llm.try_json(st, cfg, "q", "sys") == {"a": 1}
    c = calls[0]
    assert "aiplatform.googleapis.com" in c["url"] and c["url"].endswith(f"models/{llm.MODEL_DEFAULT}:generateContent")
    assert c["json"]["generationConfig"]["responseMimeType"] == "application/json"
    assert c["json"]["systemInstruction"] == {"parts": [{"text": "sys"}]}
    assert budget.summary(st)["llm_calls"] == 1 and budget.spent(st) > 0


def test_explicit_provider_wins_over_gcp_project(monkeypatch, cfg):
    monkeypatch.setenv("GCP_PROJECT", "some-project")
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "None")
    assert P.provider_name(cfg) == "none"


def test_unknown_provider_degrades_to_none_result(monkeypatch, st, cfg):
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "mystery")
    assert llm.try_json(st, cfg, "q") is None
    assert st.list_events()[0]["kind"] == "llm_unavailable"


def test_config_attribute_is_read_when_env_is_unset(st):
    class C:
        llm_provider = "ollama"
        llm_model = "llama-test"
    assert P.provider_name(C()) == "ollama" and P.model_for("ollama", C()) == "llama-test"


# --- budget --------------------------------------------------------------------------------------

def test_limit_zero_blocks_paid_providers_but_allows_ollama(monkeypatch, st, cfg):
    assert budget.limit() == 0 and not budget.allow_paid(st, 0.01)
    assert budget.can_spend(st)                                   # free work keeps running
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "anthropic")
    assert llm.try_json(st, cfg, "q") is None                     # tripwire httpx.post never ran
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("JOBAI_LLM_MODEL", "gpt-test")
    assert llm.try_json(st, cfg, "q") is None
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("JOBAI_LLM_MODEL", "llama-test")
    recorder(monkeypatch, {"message": {"content": '{"ok": true}'}, "prompt_eval_count": 5, "eval_count": 3})
    assert llm.try_json(st, cfg, "q") == {"ok": True}
    assert budget.spent(st) == 0 and budget.summary(st)["llm_calls"] == 0     # free: not counted
    assert not budget.summary(st)["stopped"]


def test_explicit_limit_allows_paid_and_hard_stops(monkeypatch, st):
    monkeypatch.setenv("JOBAI_BUDGET_LIMIT_USD", "5")
    assert budget.limit() == 5 and budget.allow_paid(st, 0.01) and budget.reserve() == 0
    budget.add_llm(st, 4.0)                                       # x1.5 = 6 >= 5
    assert budget.summary(st)["stopped"] and st.get_setting("paused") is True
    assert not budget.allow_paid(st) and not budget.can_spend(st)


def test_compat_rule_keeps_the_original_cloud_cap(monkeypatch, st):
    monkeypatch.setenv("GCP_PROJECT", "some-project")
    assert budget.limit() == 200 and budget.reserve() == 100
    s = budget.summary(st)
    assert s["cap"] == 200 and s["credit_total"] == 300 and s["credit_left_est"] == 300
    budget.add_fixed_daily(st); budget.add_infra_seconds(st, 1000)
    assert budget.spent(st) > 0                                   # cloud infra is counted
    monkeypatch.setenv("JOBAI_BUDGET_LIMIT_USD", "50")
    assert budget.limit() == 50 and budget.reserve() == 0         # an explicit limit wins


def test_local_install_counts_no_infrastructure(st):
    budget.add_fixed_daily(st); budget.add_infra_seconds(st, 10_000)
    assert budget.spent(st) == 0 and budget.can_spend(st) and not budget.summary(st)["stopped"]


@pytest.mark.parametrize("raw", ["abc", "-3", "inf", "nan"])
def test_bad_limit_fails_closed(monkeypatch, raw):
    monkeypatch.setenv("JOBAI_BUDGET_LIMIT_USD", raw)
    assert budget.limit() == 0


# --- request shapes ------------------------------------------------------------------------------

def test_anthropic_request_shape(monkeypatch, st, cfg):
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("JOBAI_BUDGET_LIMIT_USD", "10")
    calls = recorder(monkeypatch, {"content": [{"type": "text", "text": '{"answer": "x"}'}],
                                   "stop_reason": "end_turn", "usage": {"input_tokens": 100, "output_tokens": 20}})
    assert llm.try_json(st, cfg, "the prompt", "the system", max_tokens=700) == {"answer": "x"}
    c = calls[0]
    assert c["url"] == "https://api.anthropic.com/v1/messages"
    assert c["headers"]["x-api-key"] == FAKE_KEY and c["headers"]["anthropic-version"] == P.ANTHROPIC_VERSION
    b = c["json"]
    assert b["model"] == "claude-haiku-5-5" and b["max_tokens"] == 700
    assert b["messages"] == [{"role": "user", "content": "the prompt"}]
    assert b["system"].startswith("the system") and "JSON" in b["system"]
    assert "temperature" not in b
    assert budget.summary(st)["llm_calls"] == 1 and budget.spent(st) > 0


def test_anthropic_key_from_credstore(monkeypatch, st, cfg):
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("JOBAI_BUDGET_LIMIT_USD", "10")
    seen = []
    monkeypatch.setattr(P, "_credstore_get", lambda ref, cfg=None: seen.append(ref) or FAKE_KEY)
    calls = recorder(monkeypatch, {"content": [{"type": "text", "text": "{}"}], "usage": {}})
    assert llm.try_json(st, cfg, "q") == {}
    assert seen == ["llm/anthropic"] and calls[0]["headers"]["x-api-key"] == FAKE_KEY


def test_anthropic_uses_the_sdk_when_installed(monkeypatch, st, cfg):
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("JOBAI_BUDGET_LIMIT_USD", "10")
    seen = {}

    class Messages:
        def create(self, **kw):
            seen.update(kw)
            blk = types.SimpleNamespace(type="text", text='{"v": 2}')
            return types.SimpleNamespace(content=[blk], stop_reason="end_turn",
                                         usage=types.SimpleNamespace(input_tokens=3, output_tokens=4))

    class Anthropic:
        def __init__(self, api_key=None, **kw):
            seen["api_key"] = api_key
            self.messages = Messages()
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=Anthropic))
    assert llm.try_json(st, cfg, "q", "s") == {"v": 2}
    assert seen["api_key"] == FAKE_KEY and seen["model"] == "claude-haiku-5-5"
    assert seen["messages"] == [{"role": "user", "content": "q"}]


def test_openai_request_shape(monkeypatch, st, cfg):
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("JOBAI_LLM_MODEL", "gpt-test")
    monkeypatch.setenv("JOBAI_BUDGET_LIMIT_USD", "10")
    calls = recorder(monkeypatch, {"choices": [{"message": {"content": '{"k": "v"}'}}],
                                   "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    assert llm.try_json(st, cfg, "p", "s", max_tokens=300) == {"k": "v"}
    c = calls[0]
    assert c["url"] == "https://api.openai.com/v1/chat/completions"
    assert c["headers"]["Authorization"] == f"Bearer {FAKE_KEY}"
    b = c["json"]
    assert b["model"] == "gpt-test" and b["max_completion_tokens"] == 300
    assert b["response_format"] == {"type": "json_object"}
    assert b["messages"][0]["role"] == "system" and b["messages"][1] == {"role": "user", "content": "p"}
    assert budget.summary(st)["llm_calls"] == 1


def test_openai_without_model_degrades(monkeypatch, st, cfg):
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("JOBAI_BUDGET_LIMIT_USD", "10")
    assert llm.try_json(st, cfg, "p") is None
    assert "MissingModel" in st.list_events()[0]["error"]


def test_ollama_request_shape(monkeypatch, st, cfg):
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("JOBAI_LLM_MODEL", "llama-test")
    calls = recorder(monkeypatch, {"message": {"content": '{"x": 1}'}})
    assert llm.try_json(st, cfg, "p", "s", max_tokens=200) == {"x": 1}
    c = calls[0]
    assert c["url"] == "http://127.0.0.1:11434/api/chat"
    b = c["json"]
    assert b["model"] == "llama-test" and b["stream"] is False and b["format"] == "json"
    assert b["options"]["num_predict"] == 200
    assert "Authorization" not in c["headers"]


# --- secrets -------------------------------------------------------------------------------------

@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_key_never_in_logs_events_or_exceptions(monkeypatch, st, cfg, caplog, provider):
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", provider)
    monkeypatch.setenv(P.KEY_ENV[provider], FAKE_KEY)
    monkeypatch.setenv("JOBAI_LLM_MODEL", "m-test")
    monkeypatch.setenv("JOBAI_BUDGET_LIMIT_USD", "10")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: Resp({"error": FAKE_KEY}, status=401))
    caplog.set_level(logging.DEBUG)
    assert llm.try_json(st, cfg, "q") is None
    with pytest.raises(P.LLMError) as ei:
        llm.generate(st, cfg, "q")
    e = ei.value
    assert FAKE_KEY not in str(e) and FAKE_KEY not in repr(e.args)
    assert e.__cause__ is None and e.__suppress_context__
    assert str(e) == f"{provider}: HTTPStatusError (HTTP 401)"
    assert FAKE_KEY not in caplog.text and provider in caplog.text
    assert FAKE_KEY not in json.dumps(st.list_events())


def test_missing_key_reports_class_only(monkeypatch, st, cfg):
    monkeypatch.setenv("JOBAI_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("JOBAI_BUDGET_LIMIT_USD", "10")
    assert llm.try_json(st, cfg, "q") is None
    assert st.list_events()[0]["error"] == "anthropic: MissingAPIKey"

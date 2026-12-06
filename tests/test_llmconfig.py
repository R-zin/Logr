"""LOGR_LLM_* settings (logr.llmconfig): parsed and checked in one place, the
API key never shown, and a bad value stops `logr serve` and `logr daemon`."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from logr import cli, llmconfig
from logr.api import create_app
from logr.auth import AuthConfig
from logr.llmconfig import LLMConfigError, load

KEY = "sk-or-v1-SECRETKEY0123456789abcdef"
LLM_VARS = ("LOGR_LLM_PROVIDER", "LOGR_LLM_BASE_URL", "LOGR_LLM_API_KEY", "LOGR_LLM_MODEL",
            "LOGR_LLM_FALLBACK_MODEL", "LOGR_LLM_JSON_MODE", "LOGR_LLM_EXTRA_BODY", "LOGR_LLM_PRICE_IN_PER_M",
            "LOGR_LLM_PRICE_OUT_PER_M", "LOGR_LLM_BUDGET_USD", "LOGR_LLM_USER_DAILY",
            "LOGR_LLM_MAX_INPUT_TOKENS", "LOGR_LLM_MAX_OUTPUT_TOKENS")


@pytest.fixture(autouse=True)
def _no_llm_env(monkeypatch):
    for var in LLM_VARS:
        monkeypatch.delenv(var, raising=False)


def openrouter(**more: str) -> dict[str, str]:
    return {"LOGR_LLM_PROVIDER": "openrouter", "LOGR_LLM_API_KEY": KEY,
            "LOGR_LLM_MODEL": "meta-llama/llama-3.3-70b-instruct", **more}


def test_unset_means_extraction_is_off():
    assert load({}) is None
    # compose.yaml passes every variable, empty when unset
    assert load({var: "" for var in LLM_VARS}) is None
    assert load({"LOGR_LLM_BUDGET_USD": "5"}) is None  # limits alone switch nothing on


def test_openrouter_preset_fills_in_the_defaults():
    c = load(openrouter())
    assert c is not None
    assert (c.provider, c.base_url, c.model, c.json_mode) == (
        "openrouter", "https://openrouter.ai/api/v1", "meta-llama/llama-3.3-70b-instruct", "auto")
    # requests never go to an endpoint that would ignore the schema or keep the data
    assert c.extra_body == {"provider": {"require_parameters": True, "data_collection": "deny"}}
    assert (c.budget_usd, c.user_daily, c.max_input_tokens, c.max_output_tokens) == (10.0, 10, 24_000, 2_000)
    assert c.cost_from_response is True and c.fallback_model is None
    assert c.api_key == KEY


def test_extra_body_is_merged_over_the_preset():
    c = load(openrouter(LOGR_LLM_EXTRA_BODY='{"provider": {"order": ["groq"]}, "reasoning": {"effort": "low"}}'))
    assert c is not None
    assert c.extra_body == {"provider": {"require_parameters": True, "data_collection": "deny", "order": ["groq"]},
                            "reasoning": {"effort": "low"}}


def test_nim_and_custom():
    nim = load({"LOGR_LLM_PROVIDER": "nim", "LOGR_LLM_API_KEY": "nvapi-x", "LOGR_LLM_MODEL": "nvidia/m",
                "LOGR_LLM_PRICE_IN_PER_M": "0", "LOGR_LLM_PRICE_OUT_PER_M": "0"})
    assert nim is not None and nim.base_url == "https://integrate.api.nvidia.com/v1" and nim.extra_body == {}
    # a self-hosted server: no key, http on this machine or a private network, prices 0
    for url in ("http://localhost:8000/v1", "http://127.0.0.1:11434/v1", "http://10.0.0.5:8000/v1",
                "http://vllm:8000/v1"):
        c = load({"LOGR_LLM_BASE_URL": url + "/", "LOGR_LLM_MODEL": "qwen2.5:7b",
                  "LOGR_LLM_PRICE_IN_PER_M": "0", "LOGR_LLM_PRICE_OUT_PER_M": "0"})
        assert c is not None and c.provider == "custom" and c.base_url == url and c.api_key is None
    c = load({"LOGR_LLM_PROVIDER": "custom", "LOGR_LLM_BASE_URL": "https://llm.example.org/v1",
              "LOGR_LLM_MODEL": "m", "LOGR_LLM_PRICE_IN_PER_M": "0.15", "LOGR_LLM_PRICE_OUT_PER_M": "0.6",
              "LOGR_LLM_JSON_MODE": "guided_json", "LOGR_LLM_FALLBACK_MODEL": "m2", "LOGR_LLM_BUDGET_USD": "2.5",
              "LOGR_LLM_USER_DAILY": "3", "LOGR_LLM_MAX_INPUT_TOKENS": "32000", "LOGR_LLM_MAX_OUTPUT_TOKENS": "4000"})
    assert c is not None
    assert (c.json_mode, c.fallback_model, c.budget_usd, c.user_daily, c.max_input_tokens, c.max_output_tokens) == (
        "guided_json", "m2", 2.5, 3, 32_000, 4_000)
    assert c.cost_from_response is False
    assert c.cost(3_500, 800) == pytest.approx(3_500 * 0.15 / 1e6 + 800 * 0.6 / 1e6)


BAD = [
    ({"LOGR_LLM_PROVIDER": "openai"}, "LOGR_LLM_PROVIDER"),
    ({"LOGR_LLM_PROVIDER": "openrouter", "LOGR_LLM_API_KEY": KEY}, "LOGR_LLM_MODEL"),
    ({"LOGR_LLM_PROVIDER": "openrouter", "LOGR_LLM_MODEL": "m"}, "LOGR_LLM_API_KEY"),
    ({"LOGR_LLM_MODEL": "m"}, "LOGR_LLM_BASE_URL"),
    ({"LOGR_LLM_BASE_URL": "http://llm.example.org/v1", "LOGR_LLM_MODEL": "m"}, "LOGR_LLM_BASE_URL"),
    ({"LOGR_LLM_BASE_URL": "ftp://llm.example.org/v1", "LOGR_LLM_MODEL": "m"}, "LOGR_LLM_BASE_URL"),
    ({"LOGR_LLM_BASE_URL": "https://u:p@llm.example.org/v1", "LOGR_LLM_MODEL": "m"}, "LOGR_LLM_BASE_URL"),
    ({"LOGR_LLM_BASE_URL": "https://llm.example.org/v1?x=1", "LOGR_LLM_MODEL": "m"}, "LOGR_LLM_BASE_URL"),
    ({"LOGR_LLM_BASE_URL": "https://llm.example.org/v1", "LOGR_LLM_MODEL": "m"}, "LOGR_LLM_PRICE_IN_PER_M"),
    (openrouter(LOGR_LLM_MODEL="two words"), "LOGR_LLM_MODEL"),
    (openrouter(LOGR_LLM_FALLBACK_MODEL="x" * 300), "LOGR_LLM_FALLBACK_MODEL"),
    (openrouter(LOGR_LLM_JSON_MODE="xml"), "LOGR_LLM_JSON_MODE"),
    (openrouter(LOGR_LLM_EXTRA_BODY="{not json"), "LOGR_LLM_EXTRA_BODY"),
    (openrouter(LOGR_LLM_EXTRA_BODY="[1, 2]"), "LOGR_LLM_EXTRA_BODY"),
    # Logr decides these: the model gets no tools, and the format comes from LOGR_LLM_JSON_MODE
    (openrouter(LOGR_LLM_EXTRA_BODY='{"tools": []}'), "LOGR_LLM_EXTRA_BODY"),
    (openrouter(LOGR_LLM_EXTRA_BODY='{"response_format": {"type": "text"}}'), "LOGR_LLM_EXTRA_BODY"),
    (openrouter(LOGR_LLM_EXTRA_BODY='{"messages": []}'), "LOGR_LLM_EXTRA_BODY"),
    (openrouter(LOGR_LLM_EXTRA_BODY='{"stream": true}'), "LOGR_LLM_EXTRA_BODY"),
    (openrouter(LOGR_LLM_PRICE_IN_PER_M="-1"), "LOGR_LLM_PRICE_IN_PER_M"),
    (openrouter(LOGR_LLM_PRICE_OUT_PER_M="nan"), "LOGR_LLM_PRICE_OUT_PER_M"),
    (openrouter(LOGR_LLM_BUDGET_USD="ten"), "LOGR_LLM_BUDGET_USD"),
    (openrouter(LOGR_LLM_BUDGET_USD="inf"), "LOGR_LLM_BUDGET_USD"),
    (openrouter(LOGR_LLM_USER_DAILY="0"), "LOGR_LLM_USER_DAILY"),
    (openrouter(LOGR_LLM_USER_DAILY="2.5"), "LOGR_LLM_USER_DAILY"),
    (openrouter(LOGR_LLM_MAX_INPUT_TOKENS="10"), "LOGR_LLM_MAX_INPUT_TOKENS"),
    (openrouter(LOGR_LLM_MAX_OUTPUT_TOKENS="lots"), "LOGR_LLM_MAX_OUTPUT_TOKENS"),
    ({"LOGR_LLM_BUDGET_USD": "-5"}, "LOGR_LLM_BUDGET_USD"),  # checked even while extraction is off
]


@pytest.mark.parametrize(("env", "var"), BAD, ids=[f"{i}-{v}" for i, (_, v) in enumerate(BAD)])
def test_bad_settings_are_refused_naming_the_variable(env, var):
    with pytest.raises(LLMConfigError, match=var):
        load(env)


@pytest.mark.parametrize("key", [KEY + " tail", KEY + "\nX-Evil: 1", "ключ" + KEY])
def test_a_malformed_key_is_refused_without_repeating_it(key):
    with pytest.raises(LLMConfigError, match="LOGR_LLM_API_KEY") as e:
        load(openrouter(LOGR_LLM_API_KEY=key))
    assert KEY not in str(e.value)


def test_the_key_is_never_shown():
    c = load(openrouter())
    assert c is not None
    assert KEY not in repr(c) and KEY not in str(c) and KEY not in str(c.describe())
    assert c.describe()["api_key"] == "set"
    # nor in an error about another setting
    with pytest.raises(LLMConfigError) as e:
        load(openrouter(LOGR_LLM_USER_DAILY="many"))
    assert KEY not in str(e.value)


def _start(argv: list[str], monkeypatch, tmp_path) -> int:
    import logr.api
    monkeypatch.setattr(logr.api, "run", lambda *a, **kw: pytest.fail("server started"))
    monkeypatch.setattr(cli, "_make_scheduler", lambda args: pytest.fail("scheduler started"))
    return cli.main(["--db", str(tmp_path / "a.db"), *argv])


@pytest.mark.parametrize("command", ["serve", "daemon"])
def test_serve_and_daemon_refuse_bad_llm_settings_at_start(command, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LOGR_LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LOGR_LLM_API_KEY", KEY)
    monkeypatch.setenv("LOGR_LLM_MODEL", "m")
    monkeypatch.setenv("LOGR_LLM_BUDGET_USD", "lots")
    assert _start([command], monkeypatch, tmp_path) == 2
    err = capsys.readouterr().err
    assert "LOGR_LLM_BUDGET_USD" in err and KEY not in err and "Traceback" not in err


def test_the_server_refuses_them_too(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGR_LLM_PROVIDER", "nope")
    with pytest.raises(ValueError, match="LOGR_LLM_PROVIDER"):
        create_app(tmp_path / "a.db", auth=AuthConfig(mode="local"))


def test_site_says_only_whether_extraction_is_available(tmp_path, monkeypatch):
    def site() -> dict:
        return TestClient(create_app(tmp_path / "a.db", auth=AuthConfig(mode="local"))).get("/api/site").json()

    assert site()["extraction"] is False
    for k, v in openrouter(LOGR_LLM_EXTRA_BODY='{"provider": {"order": ["groq"]}}').items():
        monkeypatch.setenv(k, v)
    body = site()
    assert body["extraction"] is True
    # Phase 10.1 (a): who the text goes to is named, for the privacy page, and nothing else about it
    assert body.pop("extraction_provider") == {"preset": "openrouter", "host": "openrouter.ai"}
    text = str(body)
    for private in (KEY, "openrouter", "llama", "groq"):
        assert private not in text, private


def test_every_setting_is_documented():
    from pathlib import Path
    deploy = (Path(__file__).resolve().parents[1] / "docs" / "DEPLOY.md").read_text()
    for var in LLM_VARS:
        assert f"`{var}`" in deploy, var
    assert set(LLM_VARS) == set(llmconfig.VARIABLES)

import pytest

from tempo_data import model_pool


def test_resolve_takes_the_first_configured_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEMPO_MODEL_ARCH_REVIEWER", " acme/claude-x , acme/other ")
    assert model_pool.resolve("arch_reviewer") == "acme/claude-x"
    assert model_pool.resolve("arch_reviewer", "Claude") == "acme/other"


def test_resolve_is_none_when_nothing_fits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEMPO_MODEL_DREAMER", raising=False)
    assert model_pool.resolve("dreamer") is None
    monkeypatch.setenv("TEMPO_MODEL_DREAMER", "acme/claude-x")
    assert model_pool.resolve("dreamer", "claude") is None

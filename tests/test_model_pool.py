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


@pytest.mark.parametrize(
    ("model", "excluded"),
    [
        ("openrouter/claude-opus", "anthropic"),
        ("opencode/opus-5", "claude"),
        ("openai/gpt-5", "codex"),
        ("openrouter/o3-mini", "openai"),
        ("google/whatever", "gemini"),
        ("anthropic/deepseek-x", "claude"),
    ],
)
def test_resolve_excludes_a_family_by_any_of_its_names(
    monkeypatch: pytest.MonkeyPatch, model: str, excluded: str
) -> None:
    monkeypatch.setenv("TEMPO_MODEL_ARCH_REVIEWER", f"{model},acme/qwen-next")
    assert model_pool.resolve("arch_reviewer", excluded) == "acme/qwen-next"

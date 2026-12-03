"""Old Manifest, RAG, and vector-store settings are inert.

An upgraded instance may still carry ``QDRANT_*``, ``RAG_*``,
``VECTOR_STORE_*``, ``*_EMBEDDING_*`` and Manifest keys in its environment.
Settings must still load, expose none of the retired fields, and carry none
of those values anywhere, so the old configuration cannot reactivate the
removed features and no disable flag is needed.
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel, SecretBytes, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from moonmind.config.settings import AppSettings

_RETIRED_ENV_KEYS = (
    "QDRANT_URL",
    "QDRANT_HOST",
    "QDRANT_PORT",
    "QDRANT_ENABLED",
    "QDRANT_API_KEY",
    "VECTOR_STORE_PROVIDER",
    "VECTOR_STORE_COLLECTION_NAME",
    "RAG_ENABLED",
    "RAG_SIMILARITY_TOP_K",
    "RAG_MAX_CONTEXT_LENGTH_CHARS",
    "DEFAULT_EMBEDDING_PROVIDER",
    "GOOGLE_EMBEDDING_MODEL",
    "GOOGLE_EMBEDDING_DIMENSIONS",
    "OPENAI_EMBEDDING_MODEL",
    "OPENAI_EMBEDDING_DIMENSIONS",
    "TEMPORAL_MANIFEST_CONTINUE_AS_NEW_PHASE_THRESHOLD",
    "MOONMIND_ALLOW_MANIFEST_PATH_SOURCE",
    "WORKFLOW_MANIFEST_REQUIRED_CAPABILITIES",
)


def _values_found(settings: BaseModel, sentinels: set[str]) -> set[str]:
    """Return the sentinels that appear anywhere in a settings tree."""
    found: set[str] = set()

    def walk(value) -> None:
        if isinstance(value, BaseModel):
            for name in type(value).model_fields:
                walk(getattr(value, name, None))
        elif isinstance(value, dict):
            for key, item in value.items():
                walk(key)
                walk(item)
        elif isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                walk(item)
        else:
            if isinstance(value, (SecretStr, SecretBytes)):
                value = value.get_secret_value()
            text = value.decode() if isinstance(value, bytes) else str(value)
            found.update(sentinel for sentinel in sentinels if sentinel in text)

    walk(settings)
    return found


def test_old_manifest_and_vector_env_cannot_reactivate_removed_features(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinels = {key: f"stale-{key.lower()}" for key in _RETIRED_ENV_KEYS}
    for key, value in sentinels.items():
        monkeypatch.setenv(key, value)

    settings = AppSettings(_env_file=None)

    for field in (
        "qdrant",
        "rag",
        "google_drive",
        "default_embedding_provider",
        "vector_store_provider",
        "vector_store_collection_name",
    ):
        assert not hasattr(settings, field), field
    assert not hasattr(settings.google, "google_embedding_model")
    assert not hasattr(settings.google, "google_embedding_dimensions")
    assert not hasattr(settings.openai, "openai_embedding_model")
    assert not hasattr(settings.openai, "openai_embedding_dimensions")
    assert not hasattr(settings.temporal, "manifest_continue_as_new_phase_threshold")
    assert not hasattr(settings.workflow, "allow_manifest_path_source")
    assert not hasattr(settings.workflow, "manifest_required_capabilities")
    assert _values_found(settings, set(sentinels.values())) == set()

    # The walk is not vacuous: a settings model that still reads a retired
    # key surfaces its sentinel.
    class _LegacyVectorSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore")
        qdrant_url: str = ""

    legacy = _LegacyVectorSettings(_env_file=None)
    assert _values_found(legacy, set(sentinels.values())) == {sentinels["QDRANT_URL"]}

"""Configuration contract: .env-template never overrides an effective default.

Operators copy .env-template to .env, so every uncommented assignment becomes
live configuration for each later ``docker compose up``. Each one must equal
the default the installed stack uses without it: every Compose
``${VAR:-default}`` in docker-compose.yaml and the default of the AppSettings
field that reads the variable. A different value belongs in the template as a
commented example, where it documents the knob without selecting it.
"""

from __future__ import annotations

import importlib
import os
import re
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from pydantic import AliasChoices
from pydantic_settings import BaseSettings

ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = ROOT / ".env-template"
COMPOSE = ROOT / "docker-compose.yaml"
_OPERATORS = (":-", "-", ":?", "?", ":+", "+")


def _interpolations(text: str) -> list[tuple[str, str, str]]:
    """Return ``(name, operator, default)`` for each Compose ``${...}``.

    ``$$`` escapes interpolation for the container shell, and a default may
    itself interpolate further variables, which are returned as well.
    """

    found: list[tuple[str, str, str]] = []
    index = 0
    while index < len(text):
        if text.startswith("$$", index):
            index += 2
            continue
        if not text.startswith("${", index):
            index += 1
            continue
        depth, end = 1, index + 2
        while depth:
            if text.startswith("$$", end):
                end += 2
            elif text.startswith("${", end):
                depth, end = depth + 1, end + 2
            else:
                depth -= text[end] == "}"
                end += 1
        body = text[index + 2 : end - 1]
        name = re.match(r"[A-Za-z_][A-Za-z0-9_]*", body).group()
        rest = body[len(name) :]
        operator = next((op for op in _OPERATORS if rest.startswith(op)), "")
        default = rest[len(operator) :]
        found.append((name, operator, default))
        found.extend(_interpolations(default))
        index = end
    return found


def _compose_problems(key: str, value: str, sites: set[tuple[str, str]]) -> list[str]:
    problems = []
    for operator, default in sorted(sites):
        if operator not in ("", "-", ":-"):
            continue  # `?` and `+` state requirements or alternates, not defaults.
        if operator == ":-" and value == "":
            continue  # `:-` substitutes its default for a blank value.
        if value == default and "${" not in default:
            continue
        # A default built from other variables follows them; no literal can.
        problems.append(
            f"{key}={value!r}: docker-compose.yaml defaults it to {default!r}"
        )
    return problems


def _settings_classes(model: type[BaseSettings]) -> list[type[BaseSettings]]:
    classes = [model]
    for field in model.model_fields.values():
        nested = field.annotation
        if (
            isinstance(nested, type)
            and issubclass(nested, BaseSettings)
            and nested not in classes
        ):
            classes.extend(
                cls for cls in _settings_classes(nested) if cls not in classes
            )
    return classes


def _environment_names(classes: list[type[BaseSettings]]) -> set[str]:
    names: set[str] = set()
    for cls in classes:
        prefix = cls.model_config.get("env_prefix", "")
        for name, field in cls.model_fields.items():
            if isinstance(field.annotation, type) and issubclass(
                field.annotation, BaseSettings
            ):
                continue
            alias = field.validation_alias
            if isinstance(alias, AliasChoices):
                names.update(
                    choice for choice in alias.choices if isinstance(choice, str)
                )
            else:
                names.add(
                    alias if isinstance(alias, str) else field.alias or prefix + name
                )
    return {name.upper() for name in names}


def _blank_as_unset(value: Any) -> Any:
    """A blank and an omitted optional value both mean "not configured"."""

    if isinstance(value, dict):
        return {key: _blank_as_unset(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_blank_as_unset(item) for item in value]
    return None if value == "" else value


def _differences(default: Any, actual: Any, path: str = "") -> list[str]:
    if isinstance(default, dict) and isinstance(actual, dict):
        return [
            difference
            for key in sorted(default.keys() | actual.keys())
            for difference in _differences(
                default.get(key), actual.get(key), f"{path}.{key}"
            )
        ]
    return (
        [] if default == actual else [f"{path.lstrip('.')} {default!r} -> {actual!r}"]
    )


def test_env_template_values_equal_effective_defaults(monkeypatch) -> None:
    # Score the shipped defaults alone: no inherited environment, no .env file,
    # and a fixed machine key instead of one written into the checkout.
    for key in tuple(os.environ):
        monkeypatch.delenv(key)
    monkeypatch.setattr(
        "moonmind.security.deployment_auth.resolve_signing_key", lambda **_: bytes(32)
    )
    settings_module = importlib.import_module("moonmind.config.settings")
    classes = _settings_classes(settings_module.AppSettings)
    for cls in classes:
        monkeypatch.setitem(cls.model_config, "env_file", None)

    def effective_settings() -> Any:
        return _blank_as_unset(settings_module.AppSettings(_env_file=None).model_dump())

    defaults = effective_settings()
    settings_names = _environment_names(classes)
    compose_sites: dict[str, set[tuple[str, str]]] = {}
    for name, operator, default in _interpolations(COMPOSE.read_text(encoding="utf-8")):
        compose_sites.setdefault(name, set()).add((operator, default))

    template = dotenv_values(TEMPLATE)
    assert template, "the template declares no settings"
    problems: list[str] = []
    for key, raw in template.items():
        value = raw or ""
        problems += _compose_problems(key, value, compose_sites.get(key, set()))
        if key.upper() in settings_names:
            monkeypatch.setenv(key, value)
            try:
                changed = _differences(defaults, effective_settings())
            except ValueError as error:  # pydantic rejects the value outright
                changed = [f"rejected: {error}"]
            monkeypatch.delenv(key)
            problems += [
                f"{key}={value!r}: changes settings {change}" for change in changed
            ]
        elif key not in compose_sites and value:
            problems.append(
                f"{key}={value!r}: no Compose default or settings field declares its "
                "default; leave it blank or as a commented example"
            )

    assert not problems, "\n".join(
        [".env-template values must equal the effective defaults:", *problems]
    )

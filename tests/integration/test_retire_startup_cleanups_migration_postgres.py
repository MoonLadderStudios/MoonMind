"""PostgreSQL upgrade from 416 to head over the legacy rows startup used to repair.

MoonLadderStudios/MoonMind#5500. Production schemas use native enum and jsonb
columns, so this replays the deployment path: ``alembic upgrade head`` against a
database that still holds each legacy row shape. The SQLite unit tests in
``tests/unit/api_service/test_retire_startup_cleanups_migration.py`` cover the
full predicate matrix.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from api_service.db.models import (
    ManagedAgentProviderProfile,
    Preset,
    PresetScopeType,
    ProviderProfileAuthState,
    ProviderProfileDisabledReason,
)
from moonmind.security.resource_owner import OPERATOR_OWNER_ID
from tests.unit.api_service.test_retire_startup_cleanups_migration import (
    CURRENT_GO_MODEL,
    RETIRED_PRESET_SLUGS,
    _codex_openrouter_seed,
    _opencode_go_profile,
    _preset,
)

pytestmark = [pytest.mark.integration, pytest.mark.integration_ci]

REPO_ROOT = Path(__file__).resolve().parents[2]


def _alembic_upgrade(database_url: sa.URL, target: str) -> None:
    env = os.environ.copy()
    env.update(
        {
            "POSTGRES_HOST": str(database_url.host),
            "POSTGRES_PORT": str(database_url.port),
            "POSTGRES_USER": str(database_url.username),
            "POSTGRES_PASSWORD": str(database_url.password or ""),
            "POSTGRES_DB": str(database_url.database),
        }
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            "api_service/migrations/alembic.ini",
            "upgrade",
            target,
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr[-4000:]


def _insert_profile(session: Session, profile: ManagedAgentProviderProfile) -> None:
    """Write a profile through the table as this revision has it.

    The current model also writes columns that later revisions add, such as the
    owner the upgrade is expected to fill in.
    """

    table = sa.Table(
        ManagedAgentProviderProfile.__tablename__,
        sa.MetaData(),
        autoload_with=session.connection(),
    )
    values = {name: value for name, value in vars(profile).items() if name in table.c}
    session.execute(sa.insert(table).values(values))


def test_upgrade_repairs_legacy_rows_on_postgres(control_plane_postgres_url):
    url = make_url(control_plane_postgres_url).set(drivername="postgresql+psycopg2")
    _alembic_upgrade(url, "416_retire_unused_tables")

    engine = sa.create_engine(url)
    try:
        operator_presets = {
            "pentest-recon": {"seed_source": None},
            "speckit-orchestrate": {"created_by": uuid4()},
            "moonspec-orchestrate": {"seed_source": "  "},
        }
        with Session(engine) as session:
            _insert_profile(session, _codex_openrouter_seed())
            _insert_profile(
                session,
                _opencode_go_profile(
                    model_tiers=[
                        {
                            "label": "Runtime default",
                            "model": None,
                            "effort": "xhigh",
                            "parameters": {},
                            "annotations": {},
                        }
                    ]
                ),
            )
            for slug in RETIRED_PRESET_SLUGS:
                session.add(_preset(slug, **operator_presets.get(slug, {})))
            session.add(
                _preset(
                    "jira-orchestrate",
                    scope_type=PresetScopeType.PERSONAL,
                    scope_ref="operator",
                )
            )
            # A deployment seed not yet through the single-user conversion.
            session.add(_preset("pentest-recon", scope_type=PresetScopeType.GLOBAL))
            session.add(
                _preset("jira-implement", seed_source="presets/jira-implement.yaml")
            )
            session.commit()

        _alembic_upgrade(url, "head")

        with Session(engine) as session:
            retired = session.get(
                ManagedAgentProviderProfile, "codex_openrouter_qwen36_plus"
            )
            assert retired.enabled is False
            assert retired.auth_state == ProviderProfileAuthState.NOT_CONFIGURED
            assert (
                retired.disabled_reason
                == ProviderProfileDisabledReason.MISSING_CREDENTIALS
            )
            go = session.get(ManagedAgentProviderProfile, "opencode-go-default")
            assert go.default_model == CURRENT_GO_MODEL
            assert go.model_tiers[0]["model"] == CURRENT_GO_MODEL
            assert go.command_behavior == {"auth_state": "connected"}
            assert retired.owner_id == go.owner_id == OPERATOR_OWNER_ID
            instance = {
                preset.slug: preset.is_active
                for preset in session.scalars(
                    sa.select(Preset).where(Preset.scope_type.is_(None))
                )
            }
            legacy_scoped = {
                preset.scope_type: preset.is_active
                for preset in session.scalars(
                    sa.select(Preset).where(Preset.scope_type.is_not(None))
                )
            }

        assert legacy_scoped == {
            PresetScopeType.PERSONAL: True,
            PresetScopeType.GLOBAL: False,
        }
        unretired_seed_active = instance.pop("jira-implement")
        assert unretired_seed_active is True
        assert set(instance) == set(RETIRED_PRESET_SLUGS)
        for slug in RETIRED_PRESET_SLUGS:
            assert instance[slug] is (slug in operator_presets), slug
    finally:
        engine.dispose()

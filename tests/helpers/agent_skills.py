"""Seed deployment Skill rows for tests.

Production reads deployment Skills from ``AgentSkillDefinition`` rows joined
to their content artifact's metadata. Tests that exercise those readers store
a Skill here with the same row fields and artifact metadata the readers use.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.db.models import AgentSkillDefinition, AgentSkillFormat
from moonmind.capabilities.input_contracts import (
    contract_from_skill_markdown,
    contract_metadata_for_artifact,
)
from moonmind.services.skill_resolution import (
    extract_publish_metadata_from_skill_markdown,
    extract_required_capabilities_from_skill_markdown,
    extract_required_skill_names_from_skill_markdown,
    extract_side_effect_metadata_from_skill_markdown,
)


async def save_deployment_skill(
    session: AsyncSession,
    artifact_service,
    *,
    slug: str,
    content: str,
    title: str | None = None,
    principal: str = "system:agent-skills",
) -> AgentSkillDefinition:
    """Create or replace the current markdown content of a deployment Skill."""

    skill = (
        (
            await session.execute(
                select(AgentSkillDefinition).where(AgentSkillDefinition.slug == slug)
            )
        )
        .scalars()
        .first()
    )
    if skill is None:
        skill = AgentSkillDefinition(slug=slug, title=title or slug)
        session.add(skill)
        await session.flush()

    payload = content.encode("utf-8")
    content_digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    label = f"deployment skill '{slug}'"
    input_contract = contract_from_skill_markdown(
        content,
        skill_id=slug,
        source_label=label,
        content_digest=content_digest,
        strict=True,
    )
    artifact, _upload = await artifact_service.create(
        principal=principal,
        content_type="text/markdown",
        size_bytes=len(payload),
        sha256=content_digest.removeprefix("sha256:"),
        metadata_json={
            "skill_slug": slug,
            "format": "markdown",
            "required_skills": list(
                extract_required_skill_names_from_skill_markdown(
                    content, skill_name=slug, source_label=label
                )
            ),
            "required_capabilities": list(
                extract_required_capabilities_from_skill_markdown(
                    content, skill_name=slug, source_label=label
                )
            ),
            "publish": extract_publish_metadata_from_skill_markdown(
                content, skill_name=slug
            ),
            "sideEffect": extract_side_effect_metadata_from_skill_markdown(
                content, skill_name=slug
            ),
            "input_schema": input_contract.get("inputSchema", {}),
            "ui_schema": input_contract.get("uiSchema", {}),
            "defaults": input_contract.get("defaults", {}),
            "input_contract_digest": input_contract.get("contractDigest"),
            "input_schema_diagnostics": input_contract.get("diagnostics", []),
            "input_contract": contract_metadata_for_artifact(input_contract),
        },
    )
    artifact = await artifact_service.write_complete(
        artifact_id=artifact.artifact_id,
        principal=principal,
        payload=payload,
        content_type="text/markdown",
    )

    skill.format = AgentSkillFormat.MARKDOWN
    skill.artifact_ref = artifact.artifact_id
    skill.content_digest = content_digest
    skill.updated_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(skill)
    return skill

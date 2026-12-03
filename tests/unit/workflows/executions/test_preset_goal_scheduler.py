from moonmind.workflows.executions.preset_goal_scheduler import (
    goal_from_payloads,
    run_goal_as_instructions,
    schedule_preset_from_goal,
    workflow_is_already_authored,
)


def test_schedule_preset_from_goal_selects_jira_implement_for_issue_goal() -> None:
    schedule = schedule_preset_from_goal("Complete MM-747 from the roadmap.")

    assert schedule is not None
    assert schedule.slug == "jira-implement"
    assert schedule.issue_key == "MM-747"
    assert schedule.inputs["jira_issue_key"] == "MM-747"


def test_schedule_preset_from_goal_accepts_lowercase_jira_issue_key() -> None:
    schedule = schedule_preset_from_goal("Complete mm-747 from the roadmap.")

    assert schedule is not None
    assert schedule.slug == "jira-implement"
    assert schedule.issue_key == "MM-747"
    assert schedule.inputs["jira_issue_key"] == "MM-747"


def test_schedule_preset_from_goal_selects_github_issue_implement_for_issue_url() -> None:
    schedule = schedule_preset_from_goal(
        "Implement https://github.com/MoonLadderStudios/MoonMind/issues/123"
    )

    assert schedule is not None
    assert schedule.slug == "github-issue-implement"
    assert schedule.issue_key == "MoonLadderStudios/MoonMind#123"
    assert schedule.inputs["github_issue"] == {
        "repository": "MoonLadderStudios/MoonMind",
        "number": 123,
    }


def test_schedule_preset_from_goal_selects_breakdown_implement_for_story_goal() -> None:
    schedule = schedule_preset_from_goal(
        "Break down docs/Design.md into Jira stories for project TOOL."
    )

    assert schedule is not None
    assert schedule.slug == "jira-breakdown-implement"
    assert schedule.inputs["feature_request"].startswith("Break down docs/Design.md")
    assert schedule.inputs["jira_project_key"] == "TOOL"
    assert schedule.inputs["publish_mode"] == "pr_with_merge_automation"


def test_schedule_preset_from_goal_does_not_treat_runtime_names_as_code_keywords() -> None:
    schedule = schedule_preset_from_goal(
        "Create a security plan for my application with claude_code."
    )

    assert schedule is not None
    assert schedule.slug == "security-plan"


def test_schedule_preset_from_goal_routes_orchestrate_wording_to_jira_implement() -> None:
    schedule = schedule_preset_from_goal("Orchestrate Jira issue MM-747 with MoonSpec.")

    assert schedule is not None
    assert schedule.slug == "jira-implement"
    assert schedule.inputs["jira_issue_key"] == "MM-747"


def test_schedule_preset_from_goal_matches_split_as_a_word() -> None:
    schedule = schedule_preset_from_goal("Split docs/Design.md into Jira stories.")

    assert schedule is not None
    assert schedule.slug == "jira-breakdown-implement"


def test_schedule_preset_from_goal_leaves_a_general_goal_unscheduled() -> None:
    assert schedule_preset_from_goal("Add a repository dropdown to Create.") is None


def test_goal_scheduler_skips_authored_tasks() -> None:
    assert workflow_is_already_authored({"steps": [{"title": "Already selected"}]})
    assert workflow_is_already_authored({"taskTemplate": {"slug": "jira-implement"}})
    assert workflow_is_already_authored({"tool": {"id": "jira-issue-updater"}})


def test_an_unscheduled_goal_leads_the_instructions_it_runs_with() -> None:
    task_payload = {"goal": "Add a dropdown.", "instructions": "Follow docs/UI/CreatePage.md."}

    run_goal_as_instructions(task_payload, "Add a dropdown.")
    # A second expansion of the same payload must not repeat the goal.
    run_goal_as_instructions(task_payload, "Add a dropdown.")

    assert task_payload["instructions"] == (
        "Add a dropdown.\n\nFollow docs/UI/CreatePage.md."
    )


def test_an_unscheduled_goal_already_leading_the_instructions_is_not_repeated() -> None:
    task_payload = {"instructions": "Add a dropdown. Follow docs/UI/CreatePage.md."}

    run_goal_as_instructions(task_payload, "Add a dropdown.")

    assert task_payload["instructions"] == "Add a dropdown. Follow docs/UI/CreatePage.md."


def test_goal_from_payloads_prefers_task_goal() -> None:
    assert (
        goal_from_payloads(
            task_payload={"goal": "task goal"},
            input_payload={"goal": "input goal"},
            parameter_payload={"goal": "parameter goal"},
        )
        == "task goal"
    )


def test_security_plan_goal_selects_the_plan_and_prefills_only_stated_values() -> None:
    schedule = schedule_preset_from_goal(
        "Security plan for the shop application against ISO 27001 and general best practices."
    )

    assert schedule is not None
    assert schedule.slug == "security-plan"
    assert schedule.reason == "security_plan_goal"
    assert schedule.inputs["subject_type"] == "application"
    assert [item["id"] for item in schedule.inputs["standards"]] == [
        "iso-27001-readiness",
        "owasp-asvs-l1",
    ]

    unstated = schedule_preset_from_goal("Draft a security assessment of our platform.")
    assert unstated is not None
    assert unstated.slug == "security-plan"
    # Nothing the text does not state is guessed.
    assert unstated.inputs == {}


def test_security_wording_keeps_existing_goal_mappings() -> None:
    cases = {
        "Implement the security plan preset in Create.": None,
        "Fix the security assessment for the login page.": None,
        "Break down the security plan design into Jira stories.": "jira-breakdown-implement",
        "Security plan for MM-747.": "jira-implement",
        "Security plan for MoonLadderStudios/MoonMind#123": "github-issue-implement",
        "Add a repository dropdown to Create.": None,
    }
    for goal, slug in cases.items():
        schedule = schedule_preset_from_goal(goal)
        assert (schedule.slug if schedule else None) == slug, goal


def test_a_standard_named_like_an_issue_key_selects_the_security_plan() -> None:
    schedule = schedule_preset_from_goal(
        "Create a security plan for my application against GLI-19"
    )

    assert schedule is not None
    assert schedule.slug == "security-plan"
    assert schedule.issue_key is None
    assert [item["id"] for item in schedule.inputs["standards"]] == ["gli-19-readiness"]

    # A real issue key keeps Jira precedence beside a standard's name.
    issue = schedule_preset_from_goal("Security plan against GLI-19 for MM-747.")
    assert issue is not None
    assert issue.slug == "jira-implement" and issue.issue_key == "MM-747"

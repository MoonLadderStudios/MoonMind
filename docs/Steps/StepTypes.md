# Step Types

**Document Class:** Canonical declarative  
**Viewpoint:** Module Contract Specification  
**Owners:** MoonMind Engineering (Workflow Platform + UI)  
**Audience:** Step/catalog, workflow, API, and dashboard contributors  
**Authority:** Canonical Tool/Skill/Preset taxonomy, the Action selection that derives it, discriminated step payloads, expansion boundaries, and step provenance. Input Schema Guidance and Workflow Publishing own context binding and publication policy.  
**Owning Surface:** Step authoring normalization and executable-plan handoff  
**Related Implementation:** `moonmind/services/skill_step_inputs.py`, `api_service/data/presets/`, and the shared Create form/compiler.

**Related Docs:** `docs/Workflows/WorkflowPresetsSystem.md`, `docs/Workflows/RequiredCapabilities.md`, `docs/Workflows/WorkflowPublishing.md`, `docs/UI/CreatePage.md`, `docs/Steps/SkillSystem.md`, `docs/Steps/InputSchemaGuidance.md`, `docs/Steps/JiraIntegration.md`, `docs/Temporal/ManagedAndExternalAgentExecutionModel.md`, `docs/Steps/DockerComposeUpdateSystem.md`

## 1. Purpose

Step Type is the internal discriminator for what a step represents: its payload, task-specific input schema, validation, expansion, and runtime-plan mapping. Authors do not classify a step. They choose what to do, and the selected catalog entry determines how MoonMind represents it. Ordinary authors do not need to understand activities, registries, worker placement, or compiled publication roles.

Repository/source context, branch context, and publication are selected once at workflow level. Step Type does not create another place to edit those values.

## 2. Desired-State Summary

The canonical normalized Step Types are:

```text
tool | skill | preset
```

Tool selects a typed executable operation. Skill selects reusable agent behavior. Preset selects an authoring composition that expands into executable Tool/Skill steps before runtime.

The dashboard has no Skill / Tool / Preset selector. Each step has one optional **Action** that defaults to **Custom instructions** and lists Skills and Presets together; the selected entry's `kind` sets the type. Raw Tools are not offered there. Tool steps come from preset definitions, programmatic authoring, and existing workflows, and execute as before.

Configured Presets can remain unexpanded in the draft and submitted authoring request, but the backend expands them before creating the executable plan. Runtime correctness does not depend on a later live catalog lookup.

Custom instructions, Managed Agent, External Agent, and controlled script-runner labels are friendly names. Custom instructions and agent labels normalize to Skill execution; a controlled script runner is a typed Tool. They are not additional canonical Step Types. Runtime choice is configuration, not Step Type.

## 3. Terminology

| Term | Meaning |
| --- | --- |
| Workflow Execution | Durable user-request execution under its admitted context/policy |
| Step | User-visible unit within a draft or executable workflow |
| Step Type | Internal discriminator: tool, skill, or preset |
| Action | A step's user-facing selection: Custom instructions, or one Skill or Preset catalog entry. A field label, not a type |
| Capability | Catalog item an Action selects; an internal term, not a UI label |
| Tool | Typed, schema-backed, policy-checked executable operation |
| Skill | Portable agent-facing instructions/behavior for reasoning and open-ended work |
| Preset | Parameterized authoring composition expanded into concrete steps |
| Input Schema | Expected task values and declared semantic context bindings |
| UI Schema | Optional safe presentation hints, not authority |
| Expansion | Backend transformation of definition, validated inputs, and context |
| Provenance | Selected definition evidence, authored task inputs, ancestry, and bound-context derivation |
| Plan | Runtime artifact compiled from executable steps |
| Activity | Temporal implementation concern, not a user Step Type |

RequiredCapabilities are execution requirement tokens derived from work and effect roles, distinct from catalog capabilities. They do not grant permissions or justify duplicate selectors.

## 4. Core Invariants

Each authored step has one type and matching payload. The dashboard derives the type from the selected Action; programmatic authors state it. The selected capability supplies normalized schema/default/binding metadata. Shared forms and registered widgets render task inputs without Skill/Preset-name branches. Tools and Skills execute; Presets expand first. Source/contract evidence and ancestry remain pinned for admitted execution.

Arbitrary shell snippets and Temporal Activities are not Step Types. Historical payload readers may decode old shapes, but new authoring does not expose legacy aliases as additional authority.

Every step consumes the workflow's admitted repository/branch/publication context or an explicitly supported distinct target role. No independent generic step-level publish, repository, or branch override exists in guided, Advanced, or raw JSON. A compiler-generated execution argument can carry the projected value without becoming authored state.

## 5. Shared Capability Input Contract

```json
{
  "id": "jira-implement",
  "kind": "preset",
  "label": "Jira Implement",
  "description": "Implement a Jira issue and open a pull request.",
  "inputSchema": {},
  "uiSchema": {},
  "defaults": {}
}
```

Tools, Skills, and Presets share standard schema types, required fields/alternatives, properties, arrays, enums, formats, and safe namespaced semantics. Skills may omit a schema and retain instruction-driven use under admitted context.

`label` and `description` are what an author reads and searches in the Action picker, so a selectable entry needs a human-readable title and a description that says what choosing it does. The `id` stays the stored selection. A Skill without an authored label is listed by its name.

A validated `x-moonmind-context-binding` projects authoritative repository.name, repository.branch, or publication.policy as supported by the consumer. Bind before required/type validation; show a source explanation rather than another editor. Unknown authority-bearing bindings or caller-supplied duplicates fail before mutation. Harmless unknown presentation hints can degrade safely.

Do not infer equivalence from names. An issue repository, comparison branch, source repository, and independently admitted destination can have genuinely different roles. Their metadata and labels must express that distinction.

## 6. Step Type Taxonomy

### 6.1 tool

Tools represent explicit bounded operations such as fetching/transitioning an issue, posting an authorized comment, managed PR creation, controlled tests, or a governed deployment action. Definitions declare name, input/output schemas, authorization, worker requirements, retry/effect policy, execution binding, and errors.

```json
{
  "id": "move-jira-to-in-progress",
  "title": "Move Jira issue to In Progress",
  "type": "tool",
  "tool": {
    "name": "jira.update_issue_status",
    "inputs": {"issueKey": "PROJ-123", "targetStatus": "In Progress"}
  }
}
```

A PR-creation Tool is a publication effect under the same workflow policy, not a way to bypass None. Typed external effects still require their own authorization.

Tool steps are authored programmatically: in preset definitions, through clients such as the API and MCP, and by expansion. The dashboard does not list raw Tools as Actions. A direct operation worth choosing from the UI is exposed as a small preset, which may hold a single Tool step and names the inputs that matter. Agents still use their allowed Tools while working, and execution details show Tool operations.

### 6.2 skill

Skills represent interpretation, planning, implementation, synthesis, troubleshooting, and other agent work. They may use Tools internally, but their primary behavior remains the resolved portable Skill.

Task inputs include instructions, issue/artifact references, constraints, verification or finish choices, and permitted task specialization. Equivalent repository/branch/publication values are bound from workflow context. Runtime/Profile authoring follows its single existing selector, not a required per-Skill configuration chain.

```json
{
  "id": "implement-issue",
  "title": "Implement Jira issue",
  "type": "skill",
  "skill": {
    "name": "code.implementation",
    "inputs": {"issueKey": "PROJ-123", "instructions": "Implement the issue."}
  }
}
```

The repository and intended publishing outcome are outside this task-specific input object. The adapter can project portable arguments at execution with compiler-owned provenance.

#### Custom instructions

Custom instructions is the default Action. It normalizes to a Skill step that runs the authored instructions through the documented automatic Skill selector. It is not a fourth canonical type, a preset chosen on the author's behalf, or a grant inferred from prose. The label says what the author supplies; Automatic would leave open whether MoonMind runs the instructions or picks a procedure for them.

#### Managed and external agent shortcuts

Supported agent shortcuts normalize to Skill execution under the normal runtime-selection contract. The admitted Runtime/Profile remains authoritative. Publishing does not select a new host, native semantic implementation, or billing route.

### 6.3 preset

Presets select known reusable compositions, including Jira/GitHub implementation, breakdown, review/fix, documentation updates, and deployment verification. They collect task inputs and optional meaningful task settings, not duplicated execution-context controls. A preset may expand to one step or many, so its catalog entry states that scope.

```json
{
  "id": "apply-jira-implement",
  "title": "Jira Implement",
  "type": "preset",
  "preset": {
    "slug": "jira-implement",
    "inputs": {"jira_issue": {"key": "PROJ-123"}}
  },
  "expansionState": "not_expanded"
}
```

Generated steps retain preset identity, content/contract evidence, task input snapshot, ancestry, and bound context. A generated read-only/local-None role does not overwrite the root policy.

## 7. Schema-Driven Step Editor UX

A step shows its title, Action, the selected entry's task-specific schema inputs, source explanations, and supported advanced options. Changing the Action preserves compatible task values and clearly handles meaningful discarded inputs. It never leaves hidden stale repository or publishing values behind.

### 7.1 Action picker

Each step has one optional, searchable **Action** dropdown. A new step starts on **Custom instructions**, so typing instructions and starting the workflow needs no dropdown interaction.

The list holds Custom instructions, then Skills and Presets together. It is not split into tabs or segments by type, because picking a tab is the same classification under another control. Each entry shows its label, a short description, and a small badge: Skill or Preset, with Multiple steps or Batch where a preset's scope is consequential. An exact step count appears only when it is known. Search matches label, identifier, and description.

The selected entry supplies the initial step title, which the author can rename to tell repeated steps apart. A renamed title survives Action changes, catalog refreshes, and Preset expansion: one generated step takes it, and several keep their own titles behind it. A selected Skill or Preset missing from the current catalog stays selected with an Unavailable badge and a notice instead of silently becoming Custom instructions.

An explicitly selected Skill or Preset is the procedure that runs. Custom instructions runs the instructions as written and is never rerouted to a preset; [goal-to-preset routing](../Workflows/WorkflowPresetsSystem.md#submit-time-auto-expansion-and-goal-selection) serves goal-only requests that carry no authored step.

### 7.2 Fields after selection

Selecting an entry loads its normalized metadata and validates compatibility with the one workflow policy.

| Selected Action | Step shows |
| --- | --- |
| Custom instructions | An instructions field |
| Skill | Its required unbound inputs, plus instructions where the Skill accepts them |
| Preset | Its required inputs, a compact description of the work it includes, and View steps |

Optional settings stay behind the existing Advanced disclosure.

A Tool step already in a draft, from an applied preset, an edit, or a rerun, shows its label with a Tool badge and its typed inputs. It keeps its place, inputs, and execution behavior. Choosing another Action replaces it, and the picker cannot select a different raw Tool.

### 7.3 Generic widget registry

Shared registered components include text, textarea/markdown, numeric, checkbox, select/multi-select, structured JSON, Jira/GitHub issue and PR pickers, repository/branch pickers, supported profile/model controls, and file/artifact references. Widget availability does not authorize duplicating an existing workflow-level choice.

Guided Skill mode exposes required unbound fields and required alternatives. Optional task fields appear in Advanced. Bound fields remain read-only explanations in both. Errors focus the actual editable workflow source/target or task input.

## 8. Preset Input and Expansion Contract

Presets declare enough normalized metadata for deterministic input collection and expansion. Jira issue widgets are chosen from schema semantics, not a page branch for a known slug.

### 8.1 Compact preset and View steps

A selected preset stays one step card while it is configured: label, description, scope badge (declared steps and nested presets), and inputs. **View steps** lists the steps it will produce, read from the backend expansion for the current inputs and context without changing the draft or counting as a use of the preset. Until the required inputs are valid it shows the outline the definition declares and names the missing inputs. Changing the inputs, Action, repository, branch, publishing, or runtime marks a shown preview stale, and a response to an older request never replaces a newer one. This keeps a multi-step procedure from looking like one agent call without filling the editor with generated steps.

Starting the workflow never requires View steps or Apply.

### 8.2 Apply

Apply is optional, for an author who wants to edit generated task content for this run. The backend binds current context, validates task inputs and policy, expands the selected definition, and inserts concrete steps with provenance. Generated task content may remain editable; execution authority does not become independently editable per step.

### 8.3 Reapply

Reapply re-expands the applied definition with its saved task inputs and the current context, replacing that Apply's generated steps in place. Its confirmation explains that edited generated content will be replaced and notes a definition that changed since Apply. A repository input filled from the workflow repository follows the current repository, so an old literal never returns after the visible context changed. Generated steps embed the repository and branch they were applied for: Start refuses them after either changes, naming that control, until they are reapplied or the value is restored. Submitting applied steps never expands them again.

### 8.4 Submit-time auto-expansion

This is the ordinary path for a selected preset. The backend validates non-preset context, resolves bindings/defaults, expands all unresolved and nested presets, validates concrete steps and publication/child handoffs, and admits execution. Field-addressable errors preserve safe user inputs. A client cannot bypass this path by submitting forged resolved values.

## 9. Runtime and Payload Contract

### 9.1 Draft payload

Drafts contain Tool, Skill, or Preset steps with task inputs and selected definition evidence.

### 9.2 Create Workflow submission payload

Unresolved Presets are accepted only as authoring convenience. The shared compiler resolves them before runtime and retains one authored repository/branch/publication snapshot.

### 9.3 Runtime payload

Runtime steps are executable Tools/Skills with pinned definition, bound input, target, and effect-role evidence. They do not rediscover a live preset or Skill definition to alter admitted authority.

### 9.4 Runtime plan mapping

Tools map to typed operation plan nodes; Skills map to ordinary agent execution nodes/subordinate workflows; Presets have no unresolved runtime node by default. Temporal Activities/child workflows and runtime mechanics remain implementation details.

### 9.5 Publication roles are not Step Types

A step can be read-only, a tracker effect, a coordinator, an implementation candidate producer, or a Skill-owned existing-PR operation. The compiler derives these responsibilities from validated definitions and the single scope policy. They are not another picker or independent publish override.

An Assess → Implement → Test → Update Documentation chain shares one policy. Read-only steps need no None selector. A supported composition may publish at declared stages, but each effect has one owner and exact target. Conflicting owners/objectives require a compatible declared composition or separate workflows, not last-step-wins or most-permissive mode selection.

User-facing Auto/default resolves declared behavior. Internal Auto remains the Skill-owned execution protocol using the same unified publication evidence as managed operations. Coordinator-local None does not disable publishing children. Explicit scope None cannot run a push-requiring resolver, including fix_only, without a genuinely separate compatible non-publishing objective. A retired workspace default is not another source for either layer.

## 10. Validation Rules

### 10.1 Common validation

Require stable local identity, title/generated label, one type, matching payload, valid task values/context bindings, supported definition evidence, and pre-effect policy compatibility.

### 10.2 Tool validation

The Tool exists, inputs validate, current authority/readiness and retry/effect policy are known, and forbidden fields are absent. Arbitrary shell snippets are accepted only through an explicitly supported typed bounded command contract.

### 10.3 Skill validation

The Skill or documented automatic Skill selector resolves, optional input schema validates, required context is present, runtime compatibility is qualified, and Tool/approval policy can be enforced. Automatic Skill selection, publishing Auto, and model selection are separate concepts and cannot grant one another authority.

### 10.4 Preset validation

The preset exists, task inputs/context validate, expansion is deterministic, generated steps satisfy their own contracts, and limits/warnings are enforced. Unknown authority-sensitive defaults/bindings and incompatible policy/handoffs block rather than falling back.

Errors identify the editable task field or workflow source control and the affected step/ancestry. A missing bound repository is not a request to edit a hidden repository input.

## 11. Jira Example

A Jira workflow can contain trusted fetch and transition Tools, an implementation Skill, test Tools, managed PR publication, and trusted status/comment updates. All share the same context and policy.

A PR-URL-required transition waits for verified managed publication. An already-implemented no-change result uses its explicit trusted completion contract. None does not silently skip required handoffs while reporting full implementation success. Tracker-only work can remain independently authorized under None because code publication and tracker effects are distinct.

## 12. Naming Policy

### 12.1 Keep Tool

Tool means typed governed executable operation. Script/Executable are not replacement canonical type names. A script runner is a Tool only with its typed input, policy, and effect contract.

### 12.2 Use Action in UI; keep Step Type internal

The step field is labeled Action, not Step Type, Capability, Activity, Invocation, Command, or Script. Action is only that label: there is no `action` step type or backend field. Step Type names the discriminator in payloads, APIs, and contributor documentation. Skill, Preset, and Tool reach the UI as badges.

### 12.3 Keep Activity Temporal-specific

Activity names an implementation boundary, never another authoring category.

## 13. API Shape

```ts
type StepType = "tool" | "skill" | "preset";
type StepProvenance = {
  sourceType: "preset" | "manual";
  presetSlug?: string;
  inputSnapshot?: Record<string, unknown>;
  parentPresetPath?: string[];
};
type BaseStep = {id: string; title?: string; type: StepType; provenance?: StepProvenance};
type ToolStep = BaseStep & {type: "tool"; tool: {name: string; inputs: Record<string, unknown>}};
type SkillStep = BaseStep & {type: "skill"; skill: {name: string; inputs: Record<string, unknown>}};
type PresetStep = BaseStep & {
  type: "preset";
  preset: {slug: string; inputs: Record<string, unknown>};
  expansionState?: "not_expanded" | "applied" | "error";
};
type DraftStep = ToolStep | SkillStep | PresetStep;
type ExecutableStep = ToolStep | SkillStep;
```

These abbreviated authored shapes omit generated contract/content and context derivation evidence for readability. An arbitrary inputs map is still schema/policy validated and cannot carry forbidden repository/branch/publish duplicates.

ExpandPresetRequest carries presetSlug, task inputs, and shared context. Its response contains executable steps, provenance, safe warnings, and effective-policy explanation through the existing contract. Context is not another editable per-step scope.

## 14. Preset Definition vs Preset Use

Defining a preset and configuring one use of it are different operations on different surfaces.

| Operation | Surface |
| --- | --- |
| Create a preset, including from an existing workflow | Agent, preset API, or checked-in definition |
| Change its shared steps or defaults, review it, or delete it | Agent, preset API, or checked-in definition |
| Choose a preset, supply its task inputs, change the settings it supports for this run | Step editor |
| Inspect what a preset does | View steps |

The dashboard has no preset creation, save, edit, or delete controls. Agents maintain reusable definitions through the [preset API and checked-in definitions](../Workflows/WorkflowPresetsSystem.md#preset-definition-authoring), where each new or changed definition is validated before it becomes selectable.

Saving a composition records role/default requirements rather than copying one run's derived coordinator None into a permanent root default. It cannot hide an independent publication selection in preset inputs.

## 15. Draft and Reconstruction Semantics

Stored executable workflows are flattened and definition-bound. Drafts can retain Presets through the normal expansion path. Runtime/replay never silently refreshes a live catalog entry. Explicit draft refresh preserves task values and revalidates changed context/policy.

Edit, rerun, and remediation rebuild each step with its saved identity, inputs, attachments, and `source` provenance. Editing an applied Tool step's inputs revalidates them as typed Tool inputs and keeps the rest of its generated binding. A step whose Skill is missing from the loaded catalog, or whose Tool is missing from trusted Tool discovery, keeps its saved identity and inputs and shows a notice instead of switching. Discovery lists only some executable Tools, so admission, not the editor, decides whether a Tool still exists.

Authored, defaulted, bound, and derived values remain distinguishable. Equal historical copies can collapse only with evidence; conflicting copies, mixed per-step policies, old branch pairs, and old Auto/None meanings require the versioned reconstruction contract. No historical artifact is rewritten to look newly authored.

## 16. Migration Guidance

Compatibility is limited to known old inputs/histories with explicit readers, original digest/replay interpretation, and removal conditions. New writers use one Step Type and one workflow context. They do not keep old override aliases as permanent escape hatches.

## 17. Non-Goals

This does not replace the plan executor, create hidden runtime preset lookup, add arbitrary scripts or Activities as types, remove required historical readers prematurely, require worker-placement knowledge, collapse Tools and Skills, or create per-capability frontend forms. It does not add another publishing system.

## 18. Design decisions and conformance

The default is expanded presets, explicit step.type in payloads, Tool rather than Script, and Custom instructions as a Skill shortcut. A future linked-preset mode requires its own explicit evidence/refresh contract and is not implied here.

Conformance proves canonical type normalization from the selected Action, a Custom instructions default that starts without a selection, existing Tool steps surviving edit and rerun, shared forms, optional schema use, required alternatives, bound-value error routing, deterministic expansion, pinned runtime definitions, and provenance. It also proves no duplicate context editors, explicit policy preserved through Apply/Reapply and rerun, correct coordinator/read-only/publisher roles, target-derived PR branches, and rejection of incompatible publication/child handoffs before effects. UI labels alone do not establish runtime conformance.

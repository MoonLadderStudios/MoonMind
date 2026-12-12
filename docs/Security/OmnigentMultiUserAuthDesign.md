# Omnigent-Based Multi-User Access Design

> This is a proposed design. Nothing in it is implemented. It conflicts with
> the single-user rule in the root `AGENTS.md`, with the access model in
> [MoonMind Architecture](../MoonMindArchitecture.md#single-user-application-model),
> and with the [Single-User Application Design](../SingleUserApplicationDesign.md).
> Those stay in force until the operator changes them. This document does not
> change runtime behavior, authorize a migration, or permit weakening an
> existing access boundary. Delivery order and evidence belong in issues.

## Summary

MoonMind signs people in with Omnigent's built-in accounts, and every
credential and every workflow has exactly one owner. A person's GitHub
connections, provider profiles and secrets can be used only by workflows that
person launched. MoonMind stores no passwords and manages no accounts;
Omnigent does.

Login is off by default. With `OMNIGENT_AUTH_ENABLED=0` MoonMind keeps its
current behavior: one operator, no login, everything usable.

| Area | Design |
| --- | --- |
| Who people are | Omnigent accounts. MoonMind keeps a one-row-per-person identity map with no password or role of its own. |
| Sign-in | MoonMind's own login page, backed by Omnigent's `/auth/login` and `/auth/me`. |
| Ownership | One owner per credential, schedule and workflow. No sharing and no teams. |
| Run-as | A workflow uses only its owner's credentials, from launch through retries, children and recovery. |
| Administrators | Omnigent's existing admin flag. Admins run the deployment and can diagnose any run, but cannot launch with someone else's credentials. |
| MoonMind to Omnigent | One service account for all backend calls. |
| Isolation strength | Protects against accidental and casual cross-use. It is not a boundary against a hostile co-user or an administrator. |

```mermaid
flowchart LR
    browser["Browser<br/>sends the login, then the cookie"]
    subgraph moonmind["MoonMind"]
        admission["Sign-in and admission<br/>checks the cookie with Omnigent<br/>yields owner id and admin flag"]
        resources["Owned resources<br/>PATs, profiles, secrets, schedules<br/>exactly one owner each"]
        workflow["Workflow, run as its owner<br/>owner fixed at launch<br/>uses only that owner's credentials"]
        admission -- "owner id" --> resources
        resources -- "owner's credentials" --> workflow
    end
    subgraph omnigent["Omnigent"]
        accounts["Accounts<br/>usernames, passwords, invites, admins"]
        sessions["Sessions and hosts<br/>owned by MoonMind's service account"]
    end
    host["Host container<br/>one per step, on shared Docker<br/>gets only the owner's credentials"]
    browser --> admission
    admission -- "/auth/me" --> accounts
    workflow -- "API calls" --> sessions
    workflow -- "launches each step" --> host
    host -- "service token" --> sessions
```

Omnigent only answers who a person is. MoonMind resolves credentials for the
workflow's recorded owner and reaches Omnigent's sessions as one service
account.

Adopting this design means rewriting the single-user rule in the root
`AGENTS.md`, the access model in MoonMind Architecture, the Single-User
Application Design, and the operator-access contract in
[Authentication Contracts](AuthenticationContracts.md), each in place.

## Goals and non-goals

The goal is per-person credentials on one shared deployment, with the smallest
ownership model that makes them safe to use.

Goals:

- Require a username and password to reach MoonMind, using Omnigent's account
  system.
- Let each person add their own GitHub PATs, GitHub App connections, provider
  profiles and secrets.
- Guarantee that only the owner's workflows use those credentials, including
  unattended and recovered work.
- Keep a no-login, single-operator install working exactly as it does today.
- Keep an existing install running through the switch, including schedules
  already in flight.

Non-goals:

- Teams, shared workspaces, credential sharing or delegation.
- Roles beyond Omnigent's admin flag.
- Password, invitation, reset or single sign-on features inside MoonMind.
- Per-person quotas or billing.
- Personal API tokens for scripts. Operator admission stays cookie-only.
- Restoring the retired account tables.
- Using Omnigent's credential store or its own GitHub integration.
- Hard isolation between mutually hostile users.

## Current state

Most of the mechanism already exists. What is missing is a person's identity
inside MoonMind.

Omnigent:

| Capability | State |
| --- | --- |
| Username and password accounts | Built in. `OMNIGENT_AUTH_ENABLED=1` selects it, and Compose already passes its settings. |
| First administrator | Claimed through a setup form, or pre-seeded with `OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD`. |
| Invitations, password change, reset, delete | Built in and admin-issued. An invitation can create an admin. |
| Session check | `GET /auth/me` returns the user id, admin flag and creation time for a cookie or bearer. |
| Unattended credential | Login with `issue_refresh: true` returns a refresh token. `POST /oauth/token` returns 1-hour access tokens. |
| Sessions | Listed by owner, with no admin-sees-all. A session can be shared with another user. |
| Credential store | Not usable here. AWS KMS is the only implemented key backend, and there is no local fallback. |

MoonMind:

| Area | State |
| --- | --- |
| Admission | Network-only: loopback, an approved publication, or a trusted proxy header. Every admitted request becomes one constant principal. |
| GitHub connections | Owner, scope and allowed-principal checks exist and run again at launch. Every connection is created in system scope with the constant principal. |
| Provider profiles | An owner column exists. Its checks were removed in the single-user conversion. |
| Managed secrets | Instance-wide, with no owner. |
| Workflows | Owner type and owner id are still recorded and mirrored to the execution list. Nothing reads them for access. |
| Schedules | An owner column exists. New schedules write no owner. |
| Calls to Omnigent | Every call site sends a static bearer from `OMNIGENT_API_TOKEN`. With Omnigent auth off, none is needed. |
| Account tables | Retired by a one-way conversion. Downgrade is refused. |

## Identity and sign-in

MoonMind asks Omnigent who a request belongs to and stores only a stable owner
id for that person.

### Sign-in

1. A request with no valid session gets `401 auth_required`, and the dashboard
   shows a login form.
2. The form posts to MoonMind, which forwards the username and password to
   Omnigent's `/auth/login`.
3. MoonMind relays Omnigent's session cookie to the browser unchanged. The
   cookie is HttpOnly and scoped to the host name.
4. On each request MoonMind forwards that cookie to Omnigent's `/auth/me`. A
   200 admits the request. Anything else is a 401.
5. Sign-out forwards to Omnigent's `/auth/logout`.

### Rules

- **Validation cache:** a result is cached for at most 60 seconds per cookie.
  Streams keep their existing 5-minute revalidation.
- **Transport checks stay:** the current Host, Origin and publication checks
  run before the session check. None is loosened.
- **Cookie only:** a request carrying an `Authorization` header is still
  refused as an operator. Machine credentials keep their own endpoints.
- **One cookie, both ports:** because the cookie is scoped to the host name,
  signing in on MoonMind also signs the person in to Omnigent's own UI on the
  same host name.
- **First run:** when Omnigent reports that no administrator exists, MoonMind
  shows a create-admin form that forwards to Omnigent's `/auth/setup`.
- **Account management:** invitations, password changes, resets and deletion
  stay in Omnigent's UI. MoonMind links to it.
- **Single sign-on:** Omnigent's OIDC mode is out of scope. Its login returns
  the browser to Omnigent's own origin, not to MoonMind.

### Stable identity

Omnigent keys an account by its username and deletes the row on removal, so a
different person can later take the same name. MoonMind therefore keeps an
identity map with one row per Omnigent user id and account creation time. Each
row holds a generated owner id and a display name.

A re-created account has a new creation time, so it gets a new owner id and
inherits nothing. The map holds no password, role or lifecycle state.

### Admission result

`OperatorAdmission` carries the owner id and the admin flag from `/auth/me`.
The admin flag is read on every validation and is never stored in MoonMind.

### Mode switch

Compose passes the existing `OMNIGENT_AUTH_ENABLED` to the API as well as to
Omnigent, so one setting controls both. If the API is in login mode and
Omnigent reports no login provider, admission returns 503 and admits nobody.

## MoonMind's identity to Omnigent

MoonMind makes every backend call to Omnigent as one service account, never as
the signed-in person.

MoonMind enforces ownership itself, and Omnigent lists sessions by owner. A
dedicated account keeps MoonMind's sessions out of every person's direct
Omnigent view, an administrator's included.

| Piece | Design |
| --- | --- |
| Account | A dedicated Omnigent user, for example `moonmind-service`, created as an Omnigent admin. |
| Why admin | Omnigent's user list is admin-only, and MoonMind needs it to confirm an owner still exists before unattended work. |
| Password | Generated once into the existing API and worker secrets volume, like the signing key. It never appears in `.env`. |
| Provisioning | After the first administrator signs in, MoonMind uses that session once to invite and register the service account through Omnigent's own endpoints. |
| Token owner | One component logs in, caches the token, and renews it before expiry and on a 401. `resolved_api_token()` reads from it instead of the environment. |
| Lost password | On the next administrator sign-in, MoonMind resets the service account through Omnigent's admin reset. There is no manual repair step. |
| Host owner | `MOONMIND_OMNIGENT_EXPECTED_HOST_OWNER` is derived from the service account name. |
| Static token | An explicit `OMNIGENT_API_TOKEN` still wins, for external Omnigent servers and CI. |

### Host credentials

Keeping a host authenticated for a whole step is the riskiest part of the
design. A host reads one bearer at launch, and account-mode tokens expire: 8
hours for a session, 1 hour for a refreshed access token.

1. **Preferred:** give the host a stored login with a refresh token, so
   Omnigent's own CLI renews it.
2. **Fallback:** issue each host a fresh session token and set
   `OMNIGENT_ACCOUNTS_SESSION_TTL_HOURS` above the longest step budget. This
   also lengthens browser sessions.

A test with a short token lifetime chooses between them. A step whose host
loses authentication fails within its stall window with an error naming the
cause.

### Sessions in Omnigent's own UI

People open their sessions through MoonMind's chat view, because the service
account owns them in Omnigent. Granting each owner read access through
Omnigent's session sharing is a later option.

## Ownership model

Every owned resource has exactly one owner, and only that owner can see, change
or use it.

| Resource | Mechanism |
| --- | --- |
| GitHub PATs and App connections | The existing `workspace` scope, one scope per owner, with the owner as the only allowed principal. |
| Per-repository default connection | Already unique per scope, so each owner has their own default. |
| Managed secrets | A new owner column. A secret reference resolves only inside its owner's scope. |
| Provider profiles | The existing `owner_user_id`, enforced again on list, view, edit, delete and selection. |
| OAuth credential volumes and sign-in sessions | Owned through their provider profile. |
| Slot leases, cooldowns and usage | Unchanged. They are per profile, so they follow the profile's owner. |
| Schedules | The existing owner column, written again and enforced. |
| Workflows | The existing owner type and owner id, made authoritative. |
| Personal defaults | Settings that name a credential, such as the default provider profile, become per-owner. The settings table already has a user column. |

### Changes beyond re-enabling checks

- **Connection uniqueness:** the unique index on endpoint and GitHub owner
  gains the scope, so two people can each connect the same organization.
- **Background paths:** several GitHub paths authorize as the connection's own
  owner or as a fixed system principal. Each carries the workflow's owner
  instead.
- **Selection by id:** naming another person's profile, connection or secret
  returns "not found", the same answer as an id that does not exist.
- **Automatic selection:** profile fallback and auto-routing choose only among
  the owner's enabled profiles. With none available the launch fails with a
  clear error.
- **Retained settings rows:** the conversion treats settings rows with a user
  as predecessor data. That rule changes so new per-owner rows are read.

### Shared by everyone

Installed harnesses, system skills, system presets and templates, and worker
infrastructure stay shared.

## Execution boundary

A workflow's owner is fixed at launch and is the only identity its credentials
are resolved for.

Hiding a profile achieves nothing on its own. Without this boundary another
person could resume the workflow, message its agent, edit its schedule, or
start a child that inherits its runtime.

| Moment | Rule |
| --- | --- |
| Launch | The owner is the admitted person. Every profile, connection and secret is resolved in that owner's scope. |
| Activities | Credential resolution receives the recorded owner, never the caller of the moment. |
| Retries, Continue-As-New, interrupted-step restarts, recovery | Keep the recorded owner. |
| Child workflows and runtime inheritance | A child inherits its parent's owner. A person may name only a parent they own. |
| Schedules | Each run is owned by the schedule's owner. Only the owner edits or triggers it. |
| Issue automation | It is a schedule or workflow like any other, so it uses its owner's GitHub connection. |
| Chat, terminal attach, steering, approvals, resume | Owner only. These can make an agent reveal its credentials. |
| Cancel and terminate | Owner or administrator. |
| Run output: logs, artifacts, diffs, chat history | Owner or administrator. |
| Removed owner | Before a scheduled run or a restart, MoonMind confirms the owner still exists in Omnigent. If not, the schedule pauses and the work stops, each with a visible reason. |

Nothing ever falls back to another person's credentials.

### Workflow history

The owner travels in the existing `mm_owner_type` and `mm_owner_id` fields, so
no new workflow input is introduced. Histories recorded without an owner decode
to the instance default, which the adopting administrator owns. Replay is
checked against retained histories.

### Omnigent sessions and hosts

The service account creates every Omnigent session. A host container receives
only its owner's credentials, as it does per launch today.

## Administrators

An administrator is whoever Omnigent marks as admin. MoonMind adds no role of
its own.

| Action | Person | Administrator |
| --- | --- | --- |
| Use their own credentials and workflows | Yes | Yes |
| Launch with another person's credentials | No | No |
| Chat with or attach to another person's run | No | No |
| Read another person's run output | No | Yes |
| Cancel another person's run | No | Yes |
| Disable or delete another person's credential or schedule | No | Yes |
| Reassign a removed owner's schedules and run records | No | Yes |
| Update or restart the deployment | No | Yes |
| Change instance settings, system skills and presets | No | Yes |

A removed owner's credentials are deleted, never reassigned. Every
reassignment is recorded.

Administrators are trusted. They control the host, the database and the
secret-encryption key, so the limits above are guard rails and not protection
from an administrator.

## Existing installations and switching modes

Turning login on converts the current operator into the first owner, with no
manual data step.

### Turning login on

1. Set `OMNIGENT_AUTH_ENABLED=1` and update the stack.
2. Open MoonMind and create the first administrator.
3. MoonMind provisions its service account.
4. MoonMind assigns every existing credential, schedule and workflow to that
   administrator in one recorded transaction.
5. Existing schedules keep running, now as that administrator.

Steps in flight at the switch lose their host, because the Omnigent identity
that owns hosts changes. They restart under the existing interrupted-step rule.

Omnigent sessions created before the switch belong to its reserved `local`
user and must become reachable by the service account. Omnigent ships an
identity remap command that rewrites session grants and host ownership, and it
is the first candidate.

### Turning login off

With login off, everyone who can reach the port is again the single operator
and can use every credential. Only someone with access to the host can make
this change.

This is the recovery path when the last administrator's password is lost.
Owner values are kept, so turning login back on restores each person's
resources.

### When Omnigent is down

Nobody can sign in, and cached validations last at most 60 seconds. The
host-side deployment controller and container logs stay available.

### Deployment controller

The controller's post-update check reads a protected MoonMind route with no
credential. In login mode, a `401 auth_required` from that route is the
expected healthy answer. The controller itself is described in the
[update documentation](../Steps/DockerComposeUpdateSystem.md).

## Security limits

The design stops people from using or steering each other's work through
MoonMind. It does not make one deployment safe for mutually hostile users.

- **Administrators:** they control the host, the database and the
  secret-encryption key.
- **Shared Docker daemon:** agents run with full access inside their
  containers. Container separation is the only barrier between two people's
  steps.
- **Shared caches:** a repository or dependency cache shared across steps can
  carry one owner's private content to another. Each cache needs an audit.
- **Workspaces:** step workspaces live on a shared volume, so one step must not
  be able to read another's directory.
- **Plain HTTP:** on a network without TLS, passwords and the session cookie
  travel unencrypted.
- **Login off:** switching login off hands every credential to whoever can
  reach the port.

## Acceptance checks

Every check runs as an automated test, most of them with two accounts. None
needs a human sign-off.

| Area | Check |
| --- | --- |
| Credentials | B cannot list, read, select by id, or launch with A's profile, connection or secret. |
| Live sessions | B cannot chat with, attach to, resume, approve, or start a child from A's run. |
| Schedules | B cannot edit or trigger A's schedule. |
| Run output | B cannot read A's logs, artifacts, diffs or chat history. |
| Run-as durability | The owner survives a retry, Continue-As-New, an interrupted-step restart, a worker restart and recovery. |
| Replay | Retained production histories replay against the change. |
| Host credentials | With a short token lifetime, a host stays authenticated past expiry. |
| Upgrade journey | Existing install, login on, first administrator adopts, and a scheduled run completes with the same credentials. |
| Login off | Existing suites pass unchanged, and an install returned to login-off can use everything. |
| Removed owner | A schedule pauses with a visible reason. |
| Name reuse | A re-created account inherits nothing. |
| Mode mismatch | Login mode against a no-login Omnigent returns 503. |

## Assumptions not yet verified

The design depends on four things that have not been checked:

- Whether `omnigent host --non-interactive` renews a stored login mid-run.
- Whether Omnigent's identity remap accepts the reserved `local` user, so that
  sessions created before the switch reach the service account.
- Whether a step can read another step's workspace, or another owner's content
  in a shared cache.
- Which background GitHub paths authorize as a fixed principal. Only a sample
  was read.

## Decisions and alternatives

| Decision | Chosen | Reason | Alternative |
| --- | --- | --- | --- |
| Run output | Private to its owner and administrators. | Otherwise private-repository code leaks through artifacts and diffs. | Gate only credentials and live sessions, and accept that people read each other's runs. |
| Existing credentials and schedules | Assigned to the first administrator. | Keeps a single ownership class and keeps schedules running. | An admin-only instance pool, which adds a second ownership class. |
| Service account | An Omnigent admin. | MoonMind can confirm an owner still exists before unattended work. | A non-admin account, with removed owners retired by hand in MoonMind. |
| Administrators reading other people's runs | Allowed. | Any failure must stay diagnosable. | Denied, with diagnosis from host logs only. |
| Identity provider | Omnigent accounts, with no MoonMind user table of record. | The single-user conversion retired MoonMind's account system and refuses downgrade. | Restoring MoonMind accounts, or a separate auth proxy in front of both services. |

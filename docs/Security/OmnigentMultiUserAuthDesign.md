# Omnigent-Based Multi-User Access Design

> Optional multi-user sign-in is the adopted product direction. This design
> describes the target, not a feature shipped in the current release.
> Until implementation is verified, the
> [existing operator access contract](AuthenticationContracts.md) stays in force.
> This document does not enable login, authorize a migration, or weaken an
> access boundary.

## Summary

MoonMind signs people in with Omnigent's built-in accounts, and every
credential and every workflow has exactly one owner. A person's GitHub
connections, provider profiles and secrets can be used only by workflows that
person launched. MoonMind stores no passwords and manages no accounts;
Omnigent does.

Login is off by default. An installation that has never turned login on keeps
its current behavior: one operator, no login, everything usable.

| Area | Design |
| --- | --- |
| Who people are | Omnigent accounts. MoonMind keeps a one-row-per-person identity map with no password or role of its own. |
| Sign-in | MoonMind's own login page, backed by Omnigent's `/auth/login` and `/auth/me`. |
| Ownership | One owner per credential, schedule and workflow. No sharing and no teams. |
| Run-as | A workflow uses only its owner's credentials, from launch through retries, children and recovery. |
| Administrators | Omnigent's existing admin flag. Admins run the deployment and can diagnose any run, but cannot launch with someone else's credentials. |
| MoonMind to Omnigent | Backend calls use one non-admin machine identity. Each host container holds a credential that works for that host only. |
| Isolation | The container is the boundary. A step cannot reach another owner's credentials, files or sessions through anything MoonMind gives it. Administrators, and anyone with access to the host machine, are outside that boundary. |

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
        sessions["Sessions and hosts<br/>owned by MoonMind's machine identity"]
    end
    host["Host container<br/>one per step, on shared Docker<br/>gets only the owner's credentials"]
    browser --> admission
    admission -- "/auth/me" --> accounts
    workflow -- "machine token" --> sessions
    workflow -- "launches each step" --> host
    host -- "token for this host only" --> sessions
```

Omnigent only answers who a person is. MoonMind resolves credentials for the
workflow's recorded owner and is the only place that tells one owner's
sessions from another's.

The root `AGENTS.md` and [MoonMind Architecture](../MoonMindArchitecture.md)
state the product direction. The
[operator-only deployment design](../SingleUserApplicationDesign.md) and
[Authentication Contracts](AuthenticationContracts.md) describe the existing
behavior while login mode is implemented.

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
- Keep one owner's agent steps away from another owner's credentials, files
  and sessions, even when a step is misled by content it read.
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
- Protection from administrators, or from a container escape.

## Current state

Most of the mechanism already exists. What is missing is a person's identity
inside MoonMind, and a host credential narrower than the deployment's.

Omnigent, at the commit MoonMind pins:

| Capability | State |
| --- | --- |
| Username and password accounts | Built in. `OMNIGENT_AUTH_ENABLED=1` selects it, and Compose already passes its settings. |
| First administrator | Pre-seeded with `OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD`, or claimed by the first visitor of a setup form. Either works only while no account exists. |
| Invitations, password change, reset, delete | Built in and admin-issued. A deleted account is kept as a tombstone, and registering the name again reuses it. |
| Session check | `GET /auth/me` returns the user id, admin flag and creation time, in whole seconds. |
| Machine identity | A client-credentials grant, configured by `OMNIGENT_MACHINE_CLIENT_ID`, `OMNIGENT_MACHINE_CLIENT_SECRET_HASH` and `OMNIGENT_MACHINE_SUB`. It issues 1-hour tokens confined to session-related paths such as agents, hosts, sessions and runners, and refuses an admin principal. |
| Host identity | A launch token bound to one host id, with an expiry, issued only for hosts Omnigent starts. |
| Sessions | Listed by owner. An administrator is authorized as owner of every session, listed or not. |
| Admin recovery | A host-side roster file promotes a listed account at its next sign-in. There is no host-side password reset. |
| Credential store | Not used here. It needs AWS KMS or Vault Transit and has no local-key option. |

MoonMind:

| Area | State |
| --- | --- |
| Admission | Network-only: loopback, an approved publication, or a trusted proxy header. Every admitted request acts for one owner, the single operator. Until sign-in exists, login mode stays off whatever `OMNIGENT_AUTH_ENABLED` says. |
| Connections, secrets, provider profiles, schedules | Each has one owner, checked on every use as described under [ownership model](#ownership-model). With login off they are all the operator's. |
| Workflows | The recorded owner decides whose credentials a run uses and who may drive, cancel or read it, as described under [execution boundary](#execution-boundary). The operator's record `system`, and with login off the operator reaches every run. |
| Calls to Omnigent | A static `OMNIGENT_API_TOKEN` or, in test stacks, the machine token below. Omnigent auth off needs none. |
| Hosts | Each host container receives an Omnigent bearer in its environment and mounts one workspace path. |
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
  refused as an operator. Machine credentials keep their own endpoints, and a
  container's network position admits nothing.
- **One cookie, both ports:** because the cookie is scoped to the host name,
  signing in on MoonMind also signs the person in to Omnigent's own UI on the
  same host name.
- **Account management:** invitations, password changes and resets stay in
  Omnigent's UI. MoonMind links to it.
- **Single sign-on:** Omnigent's OIDC mode is out of scope. Its login returns
  the browser to Omnigent's own origin, not to MoonMind.

### Stable identity

Omnigent keys an account by its username and reuses a deleted account's row
when the name is registered again, so a different person can later take the
same name. MoonMind therefore keeps an identity map with one row per Omnigent
user id and account creation time. Each row holds a generated owner id and a
display name, and no password, role or lifecycle state.

A re-created account has a new creation time, so it gets a new owner id and
inherits nothing. Removing a person also retires their map row, which covers a
name reused within the same second. Omnigent's own generation id cannot be the
key, because a password reset that revokes sessions changes it.

### Admission result

`OperatorAdmission` carries the owner id and the admin flag from `/auth/me`.
The admin flag is read on every validation and is never stored in MoonMind.

### Mode switch

Compose passes the existing `OMNIGENT_AUTH_ENABLED` to the API as well as to
Omnigent, so one setting controls both. If the API is in login mode and
Omnigent reports no login provider, admission returns 503 and admits nobody.

Login mode turns on sign-in, ownership, run-as, private run output and per-host
credentials together. No supported state has login on with one of them off,
because a second account could then use the first person's credentials.

## MoonMind's identity to Omnigent

Three identities reach Omnigent, each with the least authority its job needs.
MoonMind stores no administrator credential.

| Identity | Holds | Authority |
| --- | --- | --- |
| Backend: the API and workers | The machine-client secret, in their secrets volume. | Creates and manages MoonMind's sessions and hosts as one non-admin principal. |
| Host container | A launch token for that host. | Registers that one host and runs its sessions. |
| Signed-in administrator | Their own session cookie. | Account administration, in Omnigent's UI or forwarded by MoonMind. |

### Backend

| Piece | Design |
| --- | --- |
| Principal | A dedicated non-admin name, for example `moonmind-service`. Omnigent refuses the grant for an admin, because an admin is owner of every session. |
| Principal's account | An ordinary account of the same name. Omnigent starts a runner only for a session whose owner has one, and creating it takes an administrator's invitation. Whoever signs in to it owns every MoonMind session, so its password is random and discarded. |
| Secret | Generated once into the API and worker secrets volume. Omnigent receives only its digest. Nobody types either value. |
| Cookie secret | The digest is keyed by Omnigent's cookie secret, so the stack fixes that secret instead of letting Omnigent generate one. |
| Token | One component requests a 1-hour token and requests another before expiry and on a 401. `resolved_api_token()` reads from it instead of the environment. |
| Host owner | `MOONMIND_OMNIGENT_EXPECTED_HOST_OWNER` is derived from the principal's name. |
| Static token | An explicit `OMNIGENT_API_TOKEN` still wins, for external Omnigent servers and CI. |

Omnigent refuses machine tokens on `/v1/me` and `/v1/harnesses`, so MoonMind
requests neither. `OMNIGENT_MACHINE_SUB` names the principal, and the server's
catalog function, run in its container, gives the same rows without an upstream
change.

### Host containers

A host never holds a credential that works for anything but itself. Agents run
with full permissions inside the host and read content nobody has vetted. A
deployment-wide token would let any step read or steer every owner's
sessions.

Omnigent's launch token works for one host id and is renewed while that host
stays connected. The backend registers each host, receives its token once, and
revokes it after the step.

The pinned Omnigent issues tokens only for hosts it starts. The
[reference patch](../../tests/integration/omnigent/fixtures/omnigent-host-registration.patch)
tests external host registration. At the 60-second minimum lifetime, each
30-second heartbeat renews the token so the host can reconnect after a restart.
MoonMind's launcher could instead become an Omnigent sandbox provider, but
Omnigent would then own step restarts.

Omnigent also gives each runner a 30-minute bearer with the machine principal's
full access. Login mode is not available until both credentials are confined,
with no fallback to a shared token. The staged launch adapter validates the issued
host identity and expiry, uses a separate lease-owned control volume and passes
only `OMNIGENT_HOST_TOKEN` at bootstrap. Cleanup revokes the generation-fenced
credential after removing the host. Production does not inject this adapter until
upstream issuance, renewal and runner isolation are qualified. A step whose
host loses authentication must fail within its stall window with an error naming
the cause.

### Sessions in Omnigent's own UI

People open their sessions through MoonMind's chat view, because the machine
principal owns them in Omnigent. Omnigent cannot tell one owner's sessions from
another's, so MoonMind's check is the only one.

## Ownership model

Every owned resource has exactly one owner, and only that owner can see, change
or use it.

| Resource | Mechanism |
| --- | --- |
| GitHub PATs and App connections | The `workspace` scope, one scope per owner, with the owner as the only allowed principal. |
| Per-repository default connection | Unique per scope, so each owner has their own default. |
| Managed secrets | `owner_id`. Names are unique per owner, and a reference resolves only inside its owner's scope. |
| Provider profiles | `owner_id`, checked on list, view, edit, delete and selection. `owner_user_id` is account-era provenance. |
| Default profile per runtime | One per owner. |
| OAuth credential volumes and sign-in sessions | Owned through their provider profile. |
| Slot leases, cooldowns and usage | Per profile, so they follow the profile's owner. One manager per runtime holds every owner's profiles. |
| Schedules | `owner_id`. Their runs record the same owner. |
| Workflows | The existing owner type and owner id, made authoritative. |
| Personal defaults | Settings that name a credential have one row per owner, in the `owner` scope. The instance row and its environment variable are the operator's, and nobody inherits them. |

### Rules that keep owners apart

- **Uniqueness:** connections by endpoint and GitHub owner, secrets by name,
  default profiles by runtime, and request keys are unique per owner, so two
  people can connect the same organization or reuse a name.
- **Ids unique across the instance:** a connection or profile id chosen by
  anyone but the operator gets a suffix derived from its owner, so creating one
  cannot reveal that an id is taken.
- **Background paths:** an activity resolves credentials as the recorded owner
  of its run or the nearest recorded parent, a container job as the owner of the
  run that launched it, and an account-usage refresh as the owner of the profile
  it reads. If that cannot be read, it fails instead of using anyone's. Work
  without an owner, such as image pulls, is the operator's.
- **Selection by id:** naming another person's profile, connection, secret or
  schedule gets the same answer as an id that does not exist.
- **Automatic selection:** profile fallback and auto-routing choose only among
  the owner's enabled profiles. With none available the launch fails with a
  clear error.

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
| Launch with no person | Refused in login mode, repository events included. Recording it as `system` would be a way to borrow credentials. |
| Activities | Credential resolution receives the recorded owner, never the caller of the moment. |
| Retries, Continue-As-New, interrupted-step restarts, recovery | Keep the recorded owner. |
| Child workflows and runtime inheritance | A child inherits its parent's owner. A person may name only a parent they own. |
| Schedules | Each run is owned by the schedule's owner. Only the owner edits or triggers it. |
| Issue automation | It is a schedule or workflow like any other, so it uses its owner's GitHub connection. |
| Chat, terminal attach, steering, approvals, resume | Owner only. These can make an agent reveal its credentials. |
| Cancel and terminate | Owner or administrator. |
| Run output: logs, artifacts, diffs, chat history | Owner or administrator, whose read is recorded where the owner can see it. Output stays under the control of the owner whose run made it, even when another run uses it as an input. |
| Removed owner | Their schedules pause and their work stops, each with a visible reason. |

Nothing ever falls back to another person's credentials.

The owner travels in the existing `mm_owner_type` and `mm_owner_id` fields, so
no new workflow input is introduced. Replay is checked against retained
histories.

## Isolation between steps

Agents read repositories, issues and web pages that nobody has vetted, so a
step can be turned against its neighbors without any person intending it.

| Channel | Requirement | Today |
| --- | --- | --- |
| Omnigent credential | A host's token works for that host only. | One bearer for the deployment, or none. |
| Credential volumes | A host mounts only its owner's profile volumes. | Every step on an OAuth profile shares its one writable home, which also holds transcripts, skills and settings. |
| Workspace | A host mounts only its own workspace path, never the volume root or a path another owner's step uses. | Its own path. |
| Repository and dependency caches | A cache that can hold repository content or private packages is per owner. A shared cache is read-only and holds public content only. | Hosts mount none. Their container jobs share writable Unreal and scanner caches with every caller. |
| Backend services | From inside a host, the database, object store and Temporal are unreachable, and MoonMind's API accepts only that step's own credential. | None is on the hosts' network. The egress proxy passes three API routes. Omnigent is direct. |
| Other hosts | Hosts cannot reach each other over the network. | All hosts share one open network. |

The staged owner-isolation checks require an enrollment snapshot to
match its owner's current credential volume and mount path. In login mode,
sandbox paths and existing-workspace grants must resolve to the admitted
human owner; container jobs recheck the workspace at launch and reuse
owner-keyed, label-verified private cache volumes, even for read-only caches.
Legacy/operator-only behavior remains unchanged for login-off deployments
except that enrolled non-operator credentials are fenced as well.

Login-mode host launch deliberately refuses the shared Omnigent bridge. This
is a guard, not a working private network: per-host topology, scoped host and
runner credentials, service and peer reachability probes, and the two-owner
checkout/save/restore journey still require verification before sign-in is
enabled. Other container-job workspace locator kinds fail closed until their
human ownership can be verified. Neither the synthetic tests nor the existing
single-owner deployment establish isolation in a live multi-user deployment.

## Administrators

An administrator is whoever Omnigent marks as admin. MoonMind adds no role of
its own.

| Action | Person | Administrator |
| --- | --- | --- |
| Use their own credentials and workflows | Yes | Yes |
| Launch with another person's credentials | No | No |
| Chat with or attach to another person's run | No | Not through MoonMind |
| Read another person's run output | No | Yes, recorded |
| Cancel another person's run | No | Yes |
| Disable or delete another person's credential or schedule | No | Yes |
| Remove a person, and reassign their schedules and run records | No | Yes |
| Update or restart the deployment | No | Yes |
| Change instance settings, system skills and presets | No | Yes |

Administrators are trusted. They control the host, the database and the
secret-encryption key, and Omnigent authorizes them as owner of every session
in its own UI. The limits above are guard rails and not protection from an
administrator.

### Removing a person

An administrator removes a person from MoonMind. MoonMind pauses that person's
schedules, stops their work, deletes their credentials, retires their identity
row, and then deletes the Omnigent account with the administrator's own
session. Credentials are deleted, never reassigned, and every reassignment of
schedules or run records is recorded.

MoonMind holds no administrator credential, so it cannot list accounts on its
own. A removal made directly in Omnigent is picked up the next time an
administrator is signed in to MoonMind, when MoonMind lists accounts with that
session. Until then the removed person's schedules keep running.

## Existing installations and switching modes

Turning login on converts the current operator into the first owner, with no
manual data step.

### Turning login on

1. Set `OMNIGENT_AUTH_ENABLED=1` and update the stack.
2. The stack generates the first administrator's password into a file readable
   only on the host, unless the operator supplied one, and pre-seeds it in
   Omnigent.
3. Sign in with it. MoonMind records the adoption and assigns every existing
   credential, secret, profile and schedule to that administrator in one
   transaction.
4. Existing schedules keep running, now as that administrator.

Pre-seeding matters because Omnigent otherwise gives the administrator account
to the first visitor of its setup form, and its port is reachable from the
network. On an installation that already holds credentials, that visitor would
adopt all of them. With a pre-seeded administrator the setup form is closed
from the first boot.

### Workflows recorded as `system`

Adoption does not rewrite history. It applies these rules instead:

- A workflow started before adoption with owner `system` resolves credentials
  as the adopting administrator, and its children follow it.
- From adoption on, `system` owns no credential. Maintenance work that uses
  none keeps running as `system`.
- Existing schedules get the administrator as owner, so their later runs start
  with a person as owner.
- Closed workflows, and older histories that name a retired account, keep
  their recorded owner as provenance. Administrators can read them.

### Steps and sessions in flight

Steps in flight at the switch lose their host, because the Omnigent identity
that owns hosts changes. They restart under the existing interrupted-step rule.

Omnigent sessions created before the switch belong to its reserved `local`
user. Omnigent's `debug migrate-accounts-to-oidc` command moves them and their
hosts to the machine principal, and they then accept new turns. The order
matters:

1. Create the principal's account.
2. Stop Omnigent and clear `is_admin` on `local` in its database. The remap
   would pass that flag on, and Omnigent refuses tokens for an admin. No
   Omnigent command clears it.
3. Run the remap with `--map local=<principal> --force --commit`, where
   `--force` merges into the existing account.

### Turning login off

Adoption is recorded in MoonMind's database. From then on MoonMind refuses
operator requests while login is off, with a 503 that names the cause. The
switch defaults to off, so without this rule a lost setting or a restored
configuration would hand every person's credentials to anyone who can reach the
port.

Returning to a single operator is a separate host-side setting that must be set
explicitly. It makes every owner's resources usable by the one operator and is
recorded. Owner values are kept, so turning login back on restores each
person's resources.

### Lost administrator password

Another administrator can reset it. If there is none, adding an existing
account to Omnigent's host-side admin roster promotes that account at its next
sign-in. If no other account exists, the remaining route is returning to a
single operator.

### When Omnigent is down

Nobody can sign in, and cached validations last at most 60 seconds. The
host-side deployment controller and container logs stay available.

### Deployment controller

The controller's post-update check reads a protected MoonMind route with no
credential. In login mode, a `401 auth_required` from that route is the
expected healthy answer. The controller itself is described in the
[update documentation](../Steps/DockerComposeUpdateSystem.md).

## Security limits

The design stops one owner's work from reaching another's through MoonMind. It
does not hold against the following.

- **Administrators:** they control the host, the database and the
  secret-encryption key, and can open any session in Omnigent's own UI.
- **Container escape:** steps share one Docker daemon and one kernel.
- **One machine principal:** Omnigent sees a single owner for all of
  MoonMind's sessions, so a backend credential that leaked out of the API or a
  worker would reach every owner's sessions.
- **Machine tokens:** a stolen token cannot be revoked. It expires within an
  hour, and changing the secret stops new ones.
- **Removal lag:** a person removed directly in Omnigent keeps running
  schedules until an administrator next signs in to MoonMind.
- **Plain HTTP:** on a network without TLS, passwords and the session cookie
  travel unencrypted.

## Acceptance checks

Every check runs as an automated test, most of them with two accounts. None
needs a human sign-off.

| Area | Check |
| --- | --- |
| Credentials | B cannot list, read, select by id, or launch with A's profile, connection or secret. |
| Live sessions | B cannot chat with, attach to, resume, approve, or start a child from A's run. |
| Schedules | B cannot edit or trigger A's schedule. |
| Run output | B cannot read A's logs, artifacts, diffs or chat history. An administrator's read is recorded. |
| No-owner launch | A launch with no person is refused in login mode. |
| Run-as durability | The owner survives a retry, Continue-As-New, an interrupted-step restart, a worker restart and recovery. |
| Replay | Retained production histories replay against the change. |
| Host credential | A token taken from one host cannot list sessions, reach another host's session, or call an account endpoint. A host stays authenticated past its token's first expiry. |
| Workspace and caches | A step cannot read another step's workspace, or content another owner's step wrote to a cache. |
| Backend reach | From inside a host, the database, object store and Temporal refuse or are unreachable, and the operator API returns 401. |
| Enrollment | With login on and no account claimed, Omnigent's setup form refuses. |
| Upgrade journey | Existing install, login on, first administrator adopts, and a scheduled run completes with the same credentials. |
| Login off | An install that never adopted passes existing suites unchanged. One that adopted returns 503 until the explicit return setting is set. |
| Removed owner | A schedule pauses with a visible reason. |
| Name reuse | A re-created account inherits nothing. |
| Mode mismatch | Login mode against a no-login Omnigent returns 503. |

## Dependencies

Needed from Omnigent:

| Change | Why | Needed |
| --- | --- | --- |
| A launch token for a host the machine principal registers | Per-host credentials for hosts MoonMind starts. | Required |
| A runner bearer confined to its own session | Otherwise any runner can read every session. | Required |
| A process HOME for the machine principal's sessions | Only admins may set one; profiles needing it cannot launch. | Optional |
| An immutable account id | Replaces user id plus creation time as the identity key. | Optional |
| A host-side password reset | Recovery when the only account's password is lost. | Optional |

### Check results

Omnigent was run at the pinned commit; the rest is read from MoonMind's code.

| Assumption | Result | Affects |
| --- | --- | --- |
| A machine principal with no account can run a turn in accounts mode | Fails. It registers a host and owns sessions, but starting a runner returns 401. With an account of the same name, everything works. | Backend identity |
| The identity remap accepts `local` | Holds, in the order under [steps and sessions in flight](#steps-and-sessions-in-flight). | Adoption |
| Steps share no unsafe cache | Fails for container-job caches and, within one profile, OAuth homes. | Isolation |
| A host reaches only what it needs | Fails as configured: hosts share one open network. Unverified from a running host, including whether published ports answer at its gateway. The fresh-install journey records both in `host-network-reach.json`. | Isolation |

## Decisions and alternatives

Use Omnigent's existing accounts and administrator flag. MoonMind does not
add user administration, teams, custom roles, or credential sharing. Enabling
login is opt-in. At adoption, the explicitly designated first administrator
takes ownership of the existing installation's credentials and schedules so
they continue to work without re-entry. Other users start with their own
resources. Use the existing audit mechanism for administrator reads rather than
a separate audit product. The default installation path does not change.

| Decision | Adopted | Reason | Alternative |
| --- | --- | --- | --- |
| Run output | Private to its owner and administrators. | Otherwise private-repository code leaks through artifacts and diffs. | Gate only credentials and live sessions. |
| Existing credentials and schedules | Assigned to a pre-seeded first administrator. | Keeps a single ownership class, keeps schedules running, and closes the open setup form. | An admin-only instance pool, which adds a second ownership class. |
| Backend identity | A non-admin machine client. | Omnigent builds it in, needs no stored password, and refuses admin principals. | An admin account with a stored password, which would own every session in Omnigent. |
| Host credential | A token for one host. | An agent can read whatever its host holds. | A shared backend token in each host. |
| Removed owners | Removal starts in MoonMind; removals in Omnigent are reconciled with an administrator's session. | No stored administrator credential. | A stored backend administrator credential, checked before every unattended run. |
| Login off after adoption | Refused until explicitly returned to a single operator. | The switch defaults to off. | Falling back to a single operator whenever the switch is off. |
| Administrators reading other people's runs | Allowed and recorded. | Any failure must stay diagnosable. | Denied, with diagnosis from host logs only. |
| Identity provider | Omnigent accounts, with no MoonMind user table of record. | The single-user conversion retired MoonMind's account system and refuses downgrade. | Restoring MoonMind accounts, or a separate auth proxy in front of both services. |

### Staged account bridge and adoption rehearsal

The account-session bridge forwards a single Omnigent browser session cookie
to the pinned account API, without machine credentials, shared cookie storage,
redirects, or a cached administrator role. The upstream account ID and creation
timestamp identify a durable MoonMind owner incarnation. The transactional
metadata adoption rehearsal requires the designated first administrator, not
just any administrator, and records the one-time adoption against the new owner
while preserving existing history.

This is an implementation foundation only. The sign-in form, cookie login,
session status and logout endpoints are mounted but refuse all requests until
the live-readiness gate can be qualified. No live adoption procedure exists. The sign-in capability stays false, and
an accidental enabled gate refuses admission rather than falling back to the
shared operator. Metadata adoption refuses existing OAuth volumes and native
Temporal schedules until their migration is implemented and qualified. The
upstream scoped-token, two-owner isolation, lifecycle, browser journey, and
managed activation requirements remain open; no live login may be enabled on
the strength of the disposable metadata tests. Pending account removal can
fence the affected owner's new sign-ins in the rehearsal, but the actual
schedule, workflow, secret and profile cleanup, administrator-cookie deletion
and upstream reconciliation remain to be implemented with qualified isolation.

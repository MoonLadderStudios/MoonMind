# Review Page

Owners: MoonMind Engineering
Canonical for: the Review page, review sets, the viewers for submitted files, and review decisions

This is a proposed design. The running dashboard has no Review page, and no run submits review sets yet.

## 1. Purpose

Review is where a person looks at what a run made and decides what to do with it: approve it, ask for changes, or reject it. It covers images such as concept art, audio such as voice-over and music, 3D models that can be rotated, and documents such as reports and presentations.

Review is not a file browser. Runs save thousands of files, mostly logs and working files, so it shows only what someone asked to judge. Every other file stays in the workflow's Evidence tab and in Run files (`/artifacts`).

Review never asks what the work is for, so it suits a game, a pitch deck, or a security report equally well.

## 2. What appears

Each entry is one **review set**: files to be judged together, such as four concept options, three takes of a line, or one slide deck.

A set appears only when its workflow asks for one. Create offers **Send to Review** beside **Report**, and the schedule editor offers it too. The choice is saved with the workflow or schedule, and a preset or Skill can also turn it on. A run that was asked for a set and submits none fails and says why, as one missing a required report does today, so an empty page never hides a failed request.

Reports follow the same rule. A report worth a decision is submitted as a document; the rest stay in Evidence and Security. Many runs save a [`report.primary`](../Artifacts/ReportArtifacts.md) that nobody needs to judge, such as the answer from **Convert to cron**.

`/review` opens on **Needs review**, the undecided sets, newest first. **Review history** (`/review?view=history`) holds the decided ones, and any whose files expired before a decision. Filters narrow either list by file type, repository, and source, which is the schedule or workflow the set came from. MoonMind already knows all three, so nobody has to tag anything. Each entry shows a thumbnail or type icon, its title, its source, when it arrived, and its decision.

`/review/{reviewId}` opens one set across the full width, with links to its workflow and to the previous and next sets. The workflow's Evidence tab links back.

The masthead link shows no count. No run waits on a review, so the page should not look like overdue work.

## 3. Review sets

| Part | Meaning |
| --- | --- |
| Title | What is being reviewed. |
| Note | Optional. What the run wants the reviewer to know. |
| Kind | Images, audio, 3D, or documents. A set has one kind, so it needs one viewer. |
| Items | One or more files in order, each with a short label such as `A` or `Take 2` and an optional note, such as the line being read. |
| Previous round | The set this one answers, when someone asked for changes. |

Sets are one more artifact family, not a second store. `review.item` links each file, and `review.set` links a small JSON record that orders and labels them, much as a [report bundle](../Artifacts/ReportArtifacts.md#9-report-bundle-model) refers to its parts. The workflow result carries only the reference.

MoonMind checks a set when it is submitted: each file exists, has a type that fits the kind, and is within the size limit. A bad set is an error the submitting step can fix, not a broken entry for the reviewer to find.

## 4. Viewers

| Kind | Opens | The reviewer can |
| --- | --- | --- |
| Images | PNG, JPEG, WebP, GIF, AVIF | Zoom and pan, and compare options side by side at the same zoom and position. |
| Audio | WAV, MP3, Ogg, FLAC, M4A | Play, skip along a waveform, loop a section, and switch takes without losing the position. |
| 3D | GLB | Rotate, pan, zoom, and reset the view. |
| Documents | Markdown, plain text, PDF | Read in place, and move through slides page by page. |

Some files cannot open in a browser. Their items carry a viewable copy beside the original: a GLB for an Unreal `.uasset` model, or a PDF for a PowerPoint file. The run makes the copy, because it already has the tool that made the original. The viewer shows the copy, and Download gives the original.

Viewer code loads when an entry of that kind is opened, so the list stays fast.

## 5. Decisions

A reviewer can write notes on the whole set or on one item, then choose one decision:

| Decision | What happens |
| --- | --- |
| Approve | Picks one or more items and keeps them from expiring. Nothing is merged, published, or imported. |
| Request changes | Needs a note. Starts a new run with the notes and any picked items, through the same [Continue working](../Artifacts/ArtifactPresentationContract.md#116-saved-result-presentation-in-workflow-detail) action Workflow Detail uses. That run is asked for a set too, which appears as the next round. |
| Reject | Records the decision. The files expire on their normal schedule. |

1. Runs never wait for a decision. A run submits its set and finishes, and the decision can come later or never. Review is not an approval gate, because workflow agents run unattended.
2. Request changes is unavailable until the source run has finished, and says so. Before sending, the form says that it starts a new run and which Provider Profile that run will use. Sending the same feedback again after a timeout returns that run instead of starting another.
3. A security assessment needs its authorization reviewed again before more work, so its Request changes opens Create with the notes instead of starting a run, and its button says that.

### 5.1 What an approval keeps

An approval keeps every picked item, its viewable copy, and the set's history for as long as it stands. It shows as done only once those files are confirmed kept.

1. Each round has its own decision. Asking for a revision of approved model B leaves B approved and kept, and the revision arrives undecided.
2. Decisions are added, never overwritten. Each is a `review.decision` artifact, so the history shows what was chosen, when, and with which notes.
3. Only rejecting the set, or approving it again with a different pick, drops an item. A dropped item and its copy go back to their normal retention, counted from that moment, and the page shows when they expire.
4. An approval is its own hold on a file. Dropping it never releases a pin, another approval, or a saved schedule that needs the same file.
5. The set's record and decisions are small, so they get the long retention reports have, and longer while an approval stands.

## 6. What must change first

| Need | Today |
| --- | --- |
| Larger files | Files captured from an agent's workspace are limited to 10 MiB each and 256 MiB per capture. |
| File types | Those files are saved without a type, so no viewer can be chosen for them. |
| Skipping within audio | Downloads from object storage ignore byte ranges and send the whole file. |
| Inline viewing | Only plain text, JSON, and common image types open inline. |
| Keeping approved files | Standard files expire after 30 days by default. A file has a single pin, which only MoonMind's own components can set and which replaces the one before it, so a pin cannot stand for an approval. |
| Sending files to a revision run | Continue working can pass on a run's session records, such as its transcript, but no file the agent made, and nothing at all when the run had more than one agent session. It also has its own limit of 10 MiB per file, and a copy arrives named after its artifact ID, without its file type. |

These fit together only if the whole path works. The test is a 25 MiB GLB: review it, request changes with the original picked, lose the first reply to a timeout, and retry. Exactly one revision run starts, and it receives the file whole, with its name and type.

## 7. Access and safety

Review follows the [artifact access rules](../Artifacts/ArtifactPresentationContract.md#14-security-and-access). It lists only sets from workflows the person may read, shows each file through `default_read_ref` so a restricted report appears as its redacted preview, and offers Download only when raw access is allowed.

Submitted files are untrusted. A viewer never runs a script from a file or loads anything from a remote address, and HTML and SVG files are download-only.

## 8. States, phones, and accessibility

- With nothing to review, the page explains in one sentence how sets get there.
- A failed viewer or file affects only its own item, which still shows its name, size, and any permitted Download.
- An expired or deleted file is marked unavailable. The set's title, notes, and decisions stay readable.
- On phones, options appear one at a time and switch in place, with the decision buttons in reach.
- Every viewer works with a mouse, touch, and a keyboard, and the waveform is also a labeled slider. Audio never starts and models never turn on their own.

## 9. Out of scope

Editing files, attaching notes to a spot in an image or a moment in a track, a searchable asset library, and code review, which stays in the pull request.

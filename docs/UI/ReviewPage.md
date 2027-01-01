# Review Page

Owners: MoonMind Engineering
Canonical for: the Review page, review sets, the viewers for submitted files, and review decisions

This is a proposed design. The running dashboard has no Review page, and no run submits review sets yet.

## 1. Purpose

Review is where a person looks at what a run made and decides what to do with it: approve it, ask for changes, or reject it. It covers images such as concept art, audio such as voice-over and music, 3D models that can be rotated, and documents such as reports and presentations.

Review is not a file browser. Runs save thousands of files, mostly logs and working files, so it shows only what a run deliberately puts forward. Every other file stays in the workflow's Evidence tab and in Run files (`/artifacts`).

Entries are organized by kind of file and nothing else. Review never asks what the work is for, so it suits a game, a pitch deck, or a security report equally well.

## 2. What appears

| Entry | How it gets there |
| --- | --- |
| Review set | A run submits files to be judged together, such as four concept options, three takes of a line, or one slide deck. |
| Report | A run's final [`report.primary`](../Artifacts/ReportArtifacts.md) appears as a set of one, with no extra work by the run. |

`/review` lists entries newest first, undecided ones above decided ones. One filter picks images, audio, 3D, or documents. Each entry shows a thumbnail or type icon, its title, the workflow that made it, when it arrived, and its decision.

`/review/{reviewId}` opens one entry across the full width, with links to its workflow and to the previous and next entries. The workflow's Evidence tab links back.

The masthead link shows no count. Nothing waits on a review, so the page should not look like overdue work.

## 3. Review sets

| Part | Meaning |
| --- | --- |
| Title | What is being reviewed. |
| Note | Optional. What the run wants the reviewer to know. |
| Kind | Images, audio, 3D, or documents. A set has one kind, so it needs one viewer. |
| Items | One or more files in order, each with a short label such as `A` or `Take 2` and an optional note, such as the line being read. |
| Previous round | The entry this one answers, when someone asked for changes. |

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
| Request changes | Needs a note. Starts a new run with the notes and any picked items, through the same [Continue working](../Artifacts/ArtifactPresentationContract.md#116-saved-result-presentation-in-workflow-detail) action Workflow Detail uses. The new run's set appears as the next round. |
| Reject | Records the decision. The files expire on their normal schedule. |

1. Runs never wait for a decision. A run submits its set and finishes, and the decision can come later or never. Review is not an approval gate, because workflow agents run unattended.
2. A decision can be changed. The latest one counts, and earlier ones stay in the entry's history as `review.decision` artifacts.
3. Approve shows as done only once the files are confirmed kept.
4. Request changes is unavailable until the source run has finished, and says so.
5. A security assessment needs its authorization reviewed again before more work, so its Request changes opens Create with the notes instead of starting a run.

## 6. What must change first

| Need | Today |
| --- | --- |
| Larger files | Files captured from an agent's workspace are limited to 10 MiB each and 256 MiB per capture. |
| File types | Those files are saved without a type, so no viewer can be chosen for them. |
| Skipping within audio | Downloads from object storage ignore byte ranges and send the whole file. |
| Inline viewing | Only plain text, JSON, and common image types open inline. |
| Keeping approved files | Standard files expire after 30 days by default, and only MoonMind's own components can pin one. |

## 7. Access and safety

Review follows the [artifact access rules](../Artifacts/ArtifactPresentationContract.md#14-security-and-access). It lists only entries from workflows the person may read, shows each file through `default_read_ref` so a restricted report appears as its redacted preview, and offers Download only when raw access is allowed.

Submitted files are untrusted. A viewer never runs a script from a file or loads anything from a remote address, and HTML and SVG files are download-only.

## 8. States, phones, and accessibility

- With no entries, the page explains in one sentence how they get there.
- A failed viewer or file affects only its own item, which still shows its name, size, and any permitted Download.
- An expired or deleted file is marked unavailable. The entry's title, notes, and decisions stay readable.
- On phones, options appear one at a time and switch in place, with the decision buttons in reach.
- Every viewer works with a mouse, touch, and a keyboard, and the waveform is also a labeled slider. Audio never starts and models never turn on their own.

## 9. Out of scope

Editing files, attaching notes to a spot in an image or a moment in a track, a searchable asset library, and code review, which stays in the pull request.

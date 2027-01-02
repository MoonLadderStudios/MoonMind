# Review Page

Owners: MoonMind Engineering
Canonical for: the Review page, project libraries, review sets, viewers and decisions

The review page, library and decisions remain proposed. A workflow can opt in to required review output at creation, including a schedule, and use the lease-scoped native agent submission tool. A successful workflow returns review set references; the run does not pause. Files are bounded at 32 MiB each and 128 MiB per set, with at most 32 ordered items and 32 sets per run. The original bytes and an optional viewer-compatible copy are stored separately. Review items use normal artifact retention and the ordered review-set metadata uses long retention. An optional previous set reference currently names a completed set in the same authorized run; cross-run review continuation belongs to the later decision/continuation work. Native file reads require an explicit upstream workspace-scope acknowledgement and cannot fall back to owner reach.

## 1. Purpose

Use **Review** to compare options a workflow submits and explore the project they belong to. **Needs review** shows what awaits a decision. **Review history** shows past submissions. **Library** gives those decisions context, including material that existed before MoonMind.

For example, open a mission in Tactics, start its score and browse the environment paintings while it plays. Inspect the prompt behind a painting. Follow the mission link to the screenplay, listen to one character's lines in order and compare two readings of a line. If a run submitted those takes for a decision, open the set and request a quieter delivery. A later run can use the selected take and the note.

MoonMind understands media, ordered collections and review decisions. The project supplies the vocabulary and connections that make the material meaningful. A podcast can connect artwork, interviews and transcripts by episode using the same page.

## 2. What appears

A **review set** groups files to judge together, such as four concept options, three takes of a line or one slide deck.

A set appears only when its workflow asks for one. Create offers **Send to Review** beside **Report**, and the schedule editor offers it too. The choice is saved with the workflow or schedule, and a preset or Skill can also turn it on. A run that was asked for a set and submits none fails and says why, as one missing a required report does today, so an empty page never hides a failed request.

Reports follow the same rule. Submit a report worth judging as a document. The rest stay in Evidence and Security. Many runs save a [`report.primary`](../Artifacts/ReportArtifacts.md) that nobody needs to judge, such as the answer from **Convert to cron**.

`/review` opens on **Needs review**, the undecided sets, newest first. **Review history** (`/review?view=history`) holds the decided ones, and any whose files expired before a decision. Filters narrow either list by file type, repository, and source, which is the schedule or workflow the set came from. MoonMind already knows all three, so nobody has to tag anything. Each entry shows a thumbnail or type icon, its title, its source, when it arrived, and its decision.

`/review/{reviewId}` opens one set across the full width, with links to its workflow and to the previous and next sets. The workflow's Evidence tab links back.

The [masthead](./CollectionWorkspaceLayout.md#3-navigation-contract) shows no count because no run waits for a review. A workflow can submit a set without a library. Browsing a library requires no active run and adds nothing to **Needs review**.

### 2.1 Project library

In **Library** (`/review?view=library`), choose a project and collection. Search titles, descriptions, prompts and passage text. Group or filter results using the fields the project supplies. Open an item beside the results on desktop or in place of them on a phone.

```text
Review      Needs review    Review history    [Library]

[Tactics v]     Concept art   Scene music   [Screenplay]    Favorites
[Search passages...]   [Mission: Gate]   [Speaker: Guard]   Play all

North gate                              | Who goes there?
  Who goes there?          2 takes      | [Play take 1]  [Play take 2]
  Lower the bridge.        Needs a take | Related: Concept art · Scene music

Playing    Gate at dusk    01:08 / 02:15       Previous   Pause   Next
```

An item link restores its project, collection and version. Back restores the search, filters, scroll position and keyboard focus. Links carry identifiers and view state only.

| View | What opens | What to do there |
| --- | --- | --- |
| Gallery | A grid of previews, including text-only studies | Enlarge an image, compare versions, inspect or copy a prompt variant and open the source brief. |
| Playlist | Ordered tracks with a player that stays visible across collections | Read listening notes, seek to cue markers and follow links to related material. |
| Script | Ordered passages with speakers, direction and recording status | Filter by edition or speaker, play the matching passages and audition alternate takes. Keep gaps visible and skip them during playback. |

**Play all** captures the current ordered selection. Changing filters or browsing another collection leaves that queue intact. The player title returns to the playing item. Starting another selection replaces the queue. Switching projects stops playback.

**Favorites** collects personal picks across collections, down to a particular prompt or take. A favorite survives refreshes and restarts without approving the item or extending its retention. When a library version also appears in a submission, show its decision and link to that exact set. Browsing a file alone never creates a submission.

### 2.2 Project configuration

A repository can describe the library in `.moonmind/media.yaml`. This proposed example uses the same field to connect three collections. Choosing **Scene music** from a passage filters the score to the matching mission.

```yaml
version: 1
title: Tactics
collections:
  - id: concepts
    title: Concept art
    view: gallery
    groupBy: character
    filters: [character, mission, realm]
  - id: score
    title: Scene music
    view: playlist
    filters: [mission, album]
  - id: dialogue
    title: Screenplay
    view: script
    groupBy: scene
    filters: [mission, edition, speaker, status]
relatedBy: [mission]
```

The profile selects built-in views, labels and fields. It grants no access and runs no code. For a simple collection, add a repository-relative `folder` such as `art/covers`. MoonMind indexes supported files there in path order, using filenames for titles. A collection without a folder takes its rows from a project-supplied catalog. Changing the grouping requires no change to the media.

### 2.3 Catalog and refresh

The catalog is a versioned JSON document with an ordered list of items. Each item names a collection, stable ID, version, title and optional fields. Variants have stable IDs and can carry prompts, notes, source references, previews, cue times or audio parts.

Related links match equal nonempty values of the named fields within the project. In this excerpt, the second line in the sketch above still needs a take, but its mission already has music. The `content` source refers to a revision the operator has selected.

```json
{
  "version": 1,
  "items": [
    {
      "collection": "score",
      "id": "gate-theme",
      "version": "2",
      "title": "Gate at dusk",
      "fields": { "mission": "Gate", "album": "Main score" },
      "variants": [
        { "id": "mix-a", "source": "content", "path": "SourceArt/Music/Gate.ogg" }
      ]
    },
    {
      "collection": "dialogue",
      "id": "gate-08",
      "version": "3",
      "title": "Lower the bridge.",
      "fields": {
        "mission": "Gate",
        "scene": "North gate",
        "edition": "Current",
        "speaker": "Guard",
        "status": "Needs a take"
      },
      "variants": []
    }
  ]
}
```

For Tactics, a project tool can reuse its existing art, score and screenplay readers to emit this catalog. It pairs studies with prompts, interprets cue sheets and matches recordings to the current Fountain script only when scene, passage type, role and text identify one performance. Changed or ambiguous lines stay visible as **Needs a take**. The exporter supplies trims, gain and start offsets so the player can sequence parts or play voices together. These rules stay with the project.

1. **Add project.** Choose a repository and revision through [repository access](../RepositoryAccessAndWorkspaceDesign.md). MoonMind gives the project an ID scoped to its owner that survives revision changes. For Tactics, record both the Git revision and the separate Lore Content revision selected by the project lock.
2. **Build the index.** Read declared folders or select a catalog produced by an authorized tool run against the same sources. Resolve media against those revisions or complete run artifacts. Store durable references and metadata. Originals stay with their source. A temporary workspace path or download URL cannot identify a file after a run ends.
3. **Refresh.** Choose the new revision and matching catalog. Validate the profile and index together before replacing the active snapshot. Report unsupported versions or views, invalid fields, duplicate identities and references outside the selected sources. On failure, keep the last good snapshot and display its revision alongside the error. Paginate results and load previews on demand.
4. **Keep history.** Use project, collection, item and variant IDs to find earlier choices. Bind each pick to the version reviewed. Changes to content require a new version. If the original is gone, a replacement with the same filename cannot inherit its favorite or decision.

## 3. Review sets

| Part | Meaning |
| --- | --- |
| Title | What is being reviewed. |
| Note | Optional. What the run wants the reviewer to know. |
| Kind | Images, audio, 3D, or documents. A set has one kind, so it needs one viewer. |
| Items | One or more files in order, each with a short label such as `A` or `Take 2` and an optional note, such as the line being read. |
| Previous round | The set this one answers, when someone asked for changes. |

Sets use the existing artifact store. `review.item` links each file, and `review.set` links a small JSON record that orders and labels them, much as a [report bundle](../Artifacts/ReportArtifacts.md#9-report-bundle-model) refers to its parts. The workflow result carries only the reference. An optional library link identifies the exact catalog variant and version represented by the file. Verify that match against the source content before showing a decision in Library.

MoonMind checks that each submitted file exists, fits the viewer and meets the size limit. Return errors to the submitting step before listing the set.

## 4. Viewers

| Kind | Opens | The reviewer can |
| --- | --- | --- |
| Images | PNG, JPEG, WebP, GIF, AVIF | Zoom and pan, and compare options side by side at the same zoom and position. |
| Audio | WAV, MP3, Ogg, FLAC, M4A | Play, skip along a waveform, loop a section, and switch takes without losing the position. |
| 3D | GLB | Rotate, pan, zoom, and reset the view. |
| Documents | Markdown, plain text, PDF | Read in place, and move through slides page by page. |

Some files need a viewable copy beside the original, such as a GLB for an Unreal `.uasset` model or a PDF for a PowerPoint file. The producer supplies that copy because it has the authoring tools. The viewer shows the copy, and Download gives the original when permitted.

The library and review sets load the same viewers on demand. MoonMind owns navigation, queues and decisions. A reusable media component can handle playback and waveforms without owning project files or workflow state.

## 5. Decisions

A reviewer can write notes on the whole set or on one item, then choose a decision.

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
2. Each decision adds a `review.decision` artifact that records which item versions were chosen, when and with which notes. Earlier decisions stay in history.
3. Only rejecting the set, or approving it again with a different pick, drops an item. A dropped item and its copy go back to their normal retention, counted from that moment, and the page shows when they expire.
4. An approval is its own hold on a file. Dropping it never releases a pin, another approval, or a saved schedule that needs the same file.
5. The set's record and decisions are small, so they get the long retention reports have, and longer while an approval stands.

## 6. What must change first

| Need | Today |
| --- | --- |
| Larger files | Review submission supports 32 MiB per file and 128 MiB per set, below follow-up workspace input limits. Ordinary workspace capture retains its separate 10 MiB per-file and 256 MiB per-capture limits. |
| File types | Review submission stores verified kind-compatible media types and separate originals/viewable copies. Ordinary capture still uses `application/octet-stream`; the actual browser viewers remain to be built. |
| Skipping within audio | Downloads from object storage ignore byte ranges and send the whole file. |
| Inline viewing | Only plain text, JSON, and common image types open inline. |
| Keeping approved files | Standard files expire after 30 days by default. A file has a single pin, which only MoonMind's own components can set and which replaces the one before it, so a pin cannot stand for an approval. |
| Sending files to a revision run | Continue working can pass on a run's session records, such as its transcript, but no file the agent made, and nothing at all when the run had more than one agent session. It also has its own limit of 10 MiB per file, and a copy arrives named after its artifact ID, without its file type. |

To check the full path, review a 25 MiB GLB, request changes with the original picked, lose the first reply to a timeout and retry. Exactly one revision run starts, and it receives the file whole, with its name and type.

For the library, start a cue, browse art and return to the matching passage. Refresh with a changed line. The new version shows **Needs a take** and the earlier decision still names the original recording. Load a podcast catalog grouped by episode with the same viewers to check that the dashboard needs no game-specific code.

## 7. Access and safety

Only show sets from workflows the person may read. All views follow the [artifact access rules](../Artifacts/ArtifactPresentationContract.md#14-security-and-access). Use `default_read_ref` so a restricted report shows its redacted preview. Offer Download only when raw access is allowed.

Apply current source permissions to library results, related links, notes, cached previews and media reads, including byte ranges. Recheck access when opening a favorite or passing an item to a workflow. If access is revoked, remove the affected content from view and stop playback.

Treat profiles, catalogs and media as untrusted data. Bound their size and entry counts. Resolve paths within authorized roots, including after following symlinks. Reject absolute paths, remote URLs and executable extensions. Viewers never execute embedded scripts or fetch external resources. HTML and SVG files are download-only.

## 8. States, phones, and accessibility

- With nothing to review, the page explains in one sentence how sets get there. An empty Library offers **Add project**. A filtered view with no matches offers **Clear filters**.
- A failed viewer or file affects only its own item, which still shows its name, size, and any permitted Download.
- An expired or deleted file is marked unavailable. The set's title, notes and decisions remain visible to authorized readers.
- On phones, options appear one at a time and switch in place, with the decision buttons in reach.
- Every viewer works with a mouse, touch, and a keyboard, and the waveform is also a labeled slider. Audio never starts and models never turn on their own.

## 9. Out of scope

Editing or generating media inside the viewer, arbitrary repository browsing, annotations at a pixel or timecode, and code review in pull requests.

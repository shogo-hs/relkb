---
name: recording-operations
description: Read this after you finish a task, when you ingest its log (ingest_run), rewrite it as a procedure made of steps, one per stage of the task (write_procedure), and decide whether to adopt it (decide_procedure). Also read it when you carry out a task from an adopted procedure, turn a recurring step into a skill, or share a procedure.
---

# Operation logs and procedures

This skill only covers judgments the server cannot enforce. The tools reject missing required fields, names that are not in the vocabulary, and anything over the count and length limits with `rejected:`.

## Three layers

| Layer | Who creates it | Granularity |
|---|---|---|
| Log (operations) | The machine, by ingesting a session transcript file | One tool call. Failures are kept too |
| Step | You, by reading the log and writing | One stage of the task (around 10 per task) |
| Procedure | A sequence of steps. Who decides on adoption depends on the type of change (see "Adopting or dropping a procedure" below) | One per task (more than one can be adopted) |

## Workflow

1. Call `ingest_run` **after** the task is finished. The only log it can read now is a Claude Code session transcript (JSONL). If you call it before the operation that shows the task is finished (such as the command that marks it complete) is in the transcript, the run is not judged to have reached the goal.
2. Use `from`/`to` (the positions of tool calls in the transcript) to limit the range to the calls for that task. If the transcript also contains another task (such as revising a design doc), leave it out.
3. Read the ingested operations with `read_ops(view=all)`, write a step for each stage of the task, and add them with `write_procedure`.
4. Decide whether to adopt the procedure, and write the decision back with `decide_procedure`. The table in "Adopting or dropping a procedure" below says whether you can decide or must ask a person.

## Naming the environment

For `env`, choose one name per machine, register it in the vocabulary (`kind=env`), and pass the same name every time on the same machine. In `env_kind`, write the OS and CPU type (for example `macOS 15 / arm64`). relkb compares these names to find where the same operation succeeded on one machine and failed on another (`read_ops(view=failed)` and `check`). If you give the same machine a different name, you can no longer see that difference.

## For the first ingest, use dry_run to see how names match

If the vocabulary is empty, register the task name (`task`) and the machine name (`env`) first (`vocab`). Pass the vocabulary in a call with `dry_run=true` and see how it matches. `dry_run` does not save the vocabulary, so when you call again without it, **pass the same `vocab` once more** (otherwise the call is rejected because the names are not in the vocabulary). In the list, read the matched name of every operation, one by one.

**You cannot change the contents (pattern, kind) of a registered vocabulary entry later** (passing different contents under the same name gives `vocab_conflict`). The one exception is a name registered without a pattern (the vocabulary of a shared procedure comes in as names only): pass the same name and kind with a `raw` to set it once. Set `raw` on the task's vocabulary entry (the pattern that shows the task is finished, explained below) when you first register it.

- A call that joins several commands on one line with `;` or `&&` often matches a different name from the one you want (for example, a call that merged a PR and changed its base on one line becomes "change the base"). Do not fix the pattern. Fix just that call with `names` (position to name).
- After fixing it, call again without `dry_run`.

A vocabulary pattern is a regular expression matched against "tool name + space + first line of the command" (only the tool name for tools without a command). The string starts with the tool name, so to match from the beginning, write the tool name first, as in `^Bash git push`. If several patterns match, the priority is operations that change state (`action`), then operations that check (`check`), then reads for investigation (`read`). Within the same kind, the longer pattern wins.

**In `raw` of the task's vocabulary entry (`task`), register a pattern for the operation that shows the task is finished.** If the range contains a successful call that matches the pattern, the run is judged to have "reached the goal", and you can write a procedure from it. Without the pattern, it is never judged to have reached the goal.

## Do not take "succeeded" in the log at face value

Whether an operation succeeded depends on whether the tool call returned a failure. **A script, or commands joined with `;`, is logged as "succeeded" if the whole thing ends in success, even when one part inside it failed.** relkb does not keep the output of successful calls (`read_ops(op=…)` returns only the full command and, for a failed operation, the reason). When a script or a long chain of commands is logged as succeeded, read the output of that call in the transcript file (`source`). If something inside it failed, mark that step `failed`, or write in the step's body what did not go through. During the task too, make bundled scripts stop at the first failure (check the exit status) so that you do not miss one.

## Secret values

Before anything is stored, `ingest_run` replaces values that look like secrets with `***` in commands, targets, and failure reasons: headers such as `Authorization`, passwords and signatures in URLs, values of names like `…_TOKEN=` or `--password`, and keys in well-known formats. It recognizes them by their form, so some may be missed. An ingested operation cannot be deleted, so check the `dry_run` list first (it shows only the first 120 characters of a command; read the rest in the transcript). If a value is still visible, leave that call out of the range. Do not write the values themselves in step bodies or in the vocabulary. Write the name of the environment variable, or where the value is kept.

## Writing steps

- **The granularity is a stage of the task.** Do not write one step per command. Use units like a line a person would write in a procedure by hand, such as "Merge the PRs one at a time, starting from the bottom" or "Check the quotes against the originals".
- **If an existing skill covers the step, just write the skill's name in `skill` to point to it.** Do not write its contents twice. Only when no skill covers it, write what to do in `body` (in the style of the body of a SKILL.md). A step that points to a `skill` cannot have a `body`. So if you followed a skill and it failed, or you made a judgment the skill does not cover, leave out `skill` and write in `body`, for example, "Followed skill X, but got stuck at Y".
- **In the body, write the judgments the log does not capture.** How many parts you split the work into before handing it over, which side you went with when things disagreed, why you chose that order. Tool calls only keep results, so if you do not write these here, the next person does not get them.
- **Keep the steps that failed and the steps that were not needed too** (`result` is `failed` or `unneeded`). Make it clear where you got stuck (permissions, a wrong path, a missing tool, blocked by a rule) and what you did instead.
- For why a step failed, do not copy the beginning of the logged result (the first line of the error). Write what caused it and how to avoid it next time ("The path was wrong. Run it from the root of the repository").
- Put the ids of the operations a step came from in `ops`, so that a reader can get from the procedure to the full commands that were actually run.

## Adopting or dropping a procedure

| Decision | How to call | What happens |
|---|---|---|
| Adopt | `state=adopted` | It is looked up when someone carries out the task (`view=adopted`) |
| Revise and adopt | `state=adopted` with new `steps` | A new procedure is created and replaces the old one |
| Drop | `state=dropped` | It is not looked up again |

Pass the claims that the procedure is based on in `claims`. **The list replaces all the current bases**, so even to add one, also pass the ids on the "bases" line of `read_ops(view=adopted, task=…)`. The reply lists what it took out as "Bases removed". If one of those should stay, call again with the full list.

There are two ways to decide. Either you decide and a person can review and overturn it later (human-on-the-loop), or you ask a person first (human-in-the-loop). Adding and fixing cost little and can be undone, so you decide those. Ask a person about deleting, creating something new, or a major change in how the task is done.

| Change | Who decides |
|---|---|
| Add steps or sentences to an adopted procedure, or fix the wording of its steps (no step is deleted) | You. Pass `steps` to `decide_procedure` to revise and adopt it |
| Adopt a procedure for a new task for the first time | A person |
| Delete a step, or drop a procedure (`state=dropped`) | A person |
| A draft that matches the adopted procedures by less than 70% (see the paragraph below) | A person |
| Turn a step into a skill or a hook | A person (see "Turning a step into a skill or a hook" below) |

When you decide, make sure a person can review it later and overturn it. When you revise and adopt a procedure, the old one is replaced and no longer appears in any list. So before you revise it, save the full text you got from `read_ops(view=adopted, task=…)` as a backup somewhere the user can look at later (follow the user's rules if there are any), and leave one line on what you changed and how. The person looks at the "decided" date in `read_ops(view=adopted)` to find recently adopted procedures. To overturn one, they revise and adopt it again with the full text from the backup. **If you decide without leaving them a place to look, the person is involved in name only.** If the user's rules say to ask a person, follow those rules over the table.

When you ask a person to decide, include the list of steps and any point where the logged result differs from what actually happened (the "succeeded" issue above). `write_procedure` returns how closely the sequence of steps matches the adopted procedures for the same task (as a percentage). **Below 70% is a sign that the way the task is done has changed**, so also ask the person whether to revise or drop the adopted procedure.

## Carrying out a task from a procedure

Before you start a task, look up its procedure with `read_ops(view=adopted, task=…)`. If the procedure has the recheck due mark, verify as you go. If it has a mark about a basis claim (closed, not found, or recheck due), follow the guidance in the mark to check the basis (and fix the basis with `decide_procedure` if needed) before you go on. If a step points to a skill, follow that skill. If it says what to do, follow that. To see the command that was run before, look up the step's operation with `read_ops(op=…)`. To find an operation that is not in the procedure, search every run with `read_ops(view=all, q=…)`. **Do not reuse the previous values (names, numbers, dates) as they are.**

When the task is finished, pass `used` (the id of the procedure you looked up, which must be for the same task) when you ingest it, and also `used_ok=true` if you got through to the end. This gives the procedure a "last passed" date (the time of the first operation in that run), and the recheck date is counted again from there. You can pass `used` only when you create a new run (not together with `run`, which adds to an existing one).

## Turning a step into a skill or a hook

`read_ops(view=repeats)` returns the steps of adopted procedures that runs of the task went through 5 or more times, most frequent first. The count is the number of runs that contain an operation with the same name as one of the step's source operations. Other operations with that name also match, so the count can be on the high side. The machine only suggests candidates. A person decides what to do with them.

Before you ask the person, read the step's text with `read_ops(view=adopted, task=…)` and decide which of these it is.

| Kind | Steps it suits |
|---|---|
| Hook (a script the client runs by itself at a set point) | Needs no judgment, happens at a set point, and causes trouble when forgotten |
| Skill | Nearly the same actions every time, with only the values changing. It can come with a script |
| Leave as is | Takes a single call, consists of a judgment made each time, or only has a count that came out high |

Ask about at most 3 steps, those with the largest benefit first. For each one, write the kind, why you chose that kind, the expected benefit (the count, and the calls it saves or the failures it prevents), and the effort. Do not ask about steps to leave as is. Say in one line why you left them out.

- If they choose a skill, write it to the place where your client keeps its skills, and from then on point to it with `skill` in that step. Write only that step, not the whole task.
- If they choose a hook, add it to the client's settings, and write in the step's `body` what the hook does.
- If they decline, add "Not turned into a skill or a hook (date, reason)" to the end of the step's `body`, and revise and adopt the procedure. Do not ask again unless something has changed.

## Sharing

Export an adopted procedure to a file with `share_procedure(direction=out, id=…)`, and give the file to the other person. **Before you share it, have a person read through the file.** Values that look like secrets are replaced with `***` on export too, but some may remain. Full commands, paths, machine names, and the failure reasons from the same task are included as they are. If a secret is still there, replace it with `***` in the file before you share it. When they import it with `direction=in`, the procedure is added as pending, with no decision made on it. The reply shows how it compares with the logs of every environment in the importing side's store: the steps whose last result in some environment was a failure, and the steps that are unknown because there is no log. The results of the shared operations do not count in the importing side's totals. Once they carry out the task themselves and ingest it, the procedure gets its freshness from their own log.

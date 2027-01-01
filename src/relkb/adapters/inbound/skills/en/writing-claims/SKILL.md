---
name: writing-claims
description: Read this before you write claims to relkb (before calling remember, recheck, or retire). Covers what to record as a claim, how to write the text, how to choose sources and quotes, and whether to replace, recheck, or retire a claim when something changes.
---

# Writing claims in relkb

relkb's strength is that every claim carries its sources and the period when it was true, and that outdated claims are kept instead of deleted. Record only information that benefits from this.

When to write (for example, whether to write after every piece of research) is up to the user's instructions. Without instructions, do not write. This skill only covers how to write once you have decided to.

## What to record as a claim

Record something as a claim only when it meets all four conditions.

| Condition | How to check |
|---|---|
| You can ask whether it is still true (active) | Numbers, versions, statuses, specs, policies, research conclusions, decisions, short procedures |
| It is one paragraph that makes sense without the surrounding document | The text is at most 1,000 characters (500 in Japanese or Chinese) |
| You can point to a source and recheck it there | A URL, command output, a note or other material stored on the server (`doc:d<number>`), a file, something a person said (`person:<name>`) |
| It can change over time or turn out to be wrong | Even after it changes, someone will want to ask what it was at a given time |

These do not fit: rules that must be followed every time (claims only appear when someone searches, so put such rules in the agent's own instruction files), work progress, and guesses without a source. Long documents (design docs, long procedures, background, anything that needs its section order and tables) do not fit as claims either. Store them on the server as documents and use them as sources for the claims that state their conclusions, so readers can get to them from the claims (see skill://keeping-documents/SKILL.md). If in doubt, ask: "Six months from now, will someone want to know what this was at the time?"

Do not write the same fact in both relkb and another document. If you copy it to both, one goes stale and they disagree. But do keep any document that is the source of a claim (a primary record such as a design doc or a measurement note). Read the values in that document as a record of the time of that version, and search relkb for the current values.

## Writing the text

- Search results are read one at a time, without the surrounding document. Do not use words that point to other sentences, such as "this", "the above", or "likewise". Say in the text what the claim is about.
- Put one thing in each claim. If you pack two facts that change at different times (such as a version and a price) into one claim, you cannot replace just the one that changed. If the text is about to exceed 1,000 characters, check whether it is really two facts before you trim the wording.
- Choose the kind: `fact` for a fact; `inference` for a judgment derived from facts (a conclusion you reach by combining checked facts, such as "cannot be used for X" or "could become Y"); `decision` for something that was decided; `procedure` for a short procedure; `lesson` for a record of what was learned from feedback or a failure. A `lesson` exists to keep, with sources, when and from what something was learned. The rule itself, the sentence to follow every time, belongs in the agent's own instruction files. Separate a measured value ("the Pod was created on December 1") as `fact`, a threshold set by a person ("investigate after 14 days") as `decision`, and a judgment that applies the threshold ("it has probably been abandoned") as `inference`. Do not write values that depend on the clock, such as "N days ago", because they change every time the claim is read.
- Link every `inference` to at least one claim for the facts it rests on, with `based_on` (without one, the call is rejected). If a fact it rests on is not a claim yet, remember that fact first and then link it. When a basis claim is replaced or closed, the inference, and any inference built on top of it, gets the "basis closed" mark as a signal to review it. When a basis claim passes its recheck date and becomes recheck due, the "basis recheck due" mark appears without waiting for the basis to close. That mark goes away once you `recheck` the basis claim and its next recheck date is today or later. If you replace the basis claim (`remember` with `replaces`) or `retire` it, the mark changes to "basis closed", which is the signal to review this claim. An inference whose only sources are URLs or documents does not record what it depends on, and gets no mark when its basis changes.
- Link a `decision` with `based_on` too, when a fact it was made for is a claim (if that fact is not a claim yet, remember it first). Writing "because the free plan covers 500" in the text is not enough: when the limit changes, the decision gets no mark.
- For decisions and lessons, add a `person:<name>` source with the words of the person who made the decision or gave the feedback.
- `valid_from` is the day the fact became true in the world. Pass it if the source states it (release date, publication date, date decided, date measured). If the source does not, omit it instead of guessing. Omitting it sets today, which means "true at least as of today". When it became true is not recorded. In search results, `history`, and `relkb read`, a fact whose `valid_from` equals the day it was recorded is shown with "same as the day recorded; may not be the actual start date". (This remark is not added to a claim that replaced another one, because `replaces` requires `valid_from`, or to a claim whose period of being true is empty.) A guessed date is treated as the day the fact became true.
- Use the same `scope` for claims about the same thing. The check for similar claims only looks within the same scope, so splitting the scope lets duplicates through.

## Choosing sources and quotes

- Use a primary source that can be rechecked as the `locator`: the URL of a page you read, command output (write the exact command you ran, for example `command:gh pr view 2640 --json state`), a file path, or something a person said (`person:<name>`). A path to a file that exists only on your machine (such as downloaded material) cannot be opened from other machines, so store the file on the server as a document and use its `doc:d<number>` as the source.
- Do not use a list of search results (titles and snippets) as a source. Use the page you opened and read. Prefer official documentation, specs, and source code over explanatory articles.
- Copy the `quote` from that location verbatim. Do not summarize, paraphrase, or translate. Choose a passage that contains the key part of the claim (the number, the version, the sentence that states the decision). A later recheck uses this quote to find the same passage.
- Use numbers that appear in the original of a source. If you copied a number from a note or other material, add that material (its original) as a source too. The server compares the numbers in the text with the originals of the sources, and if one is missing, both the `remember` reply and search results say "number not in original" (dates, single-digit numbers, and model numbers are not compared). A value you calculated from the original is fine as it is if the text says so. If the same URL was fetched again and a number is gone from the latest original and remains only in an older version, the mark is "number only in an older original". That is fine for a claim about a past value or version. For a claim about the current value, read the latest original again.
- To quote a web page, have the server fetch the page as an original with `fetch_doc`, copy from the body you read with `read_doc`, and write the page's URL as the source (the original's document number cannot be used as a source). Search tools do not return the page body, and tools that fetch pages may return an answer to your question instead of the page, so neither can be treated as the original. The server checks quotes against the body for URLs and for documents stored on the server. A URL with no original on the server cannot be a source, so fetch it with `fetch_doc` first. Do not use the command that fetched a page as the source. Use the page's URL.

## When something changes or you recheck it

Read the source again, then choose the tool from this table.

| What you found | Tool to use |
|---|---|
| Still true | `recheck`. Pass the place you read again and a quote from it as a new source. The checked-on date advances (it may not when you quote a note or pass an old date. See skill://keeping-documents/SKILL.md) |
| The contents changed | `remember` the new contents with `replaces` (the id of the claim to replace), `valid_from` (the day it changed), and `replace_reason` |
| It was wrong from the start | If you know the correct contents, `remember` them with `replaces`, `was_wrong`, and `replace_reason`. Set `valid_from` to when the correct contents became true (it may be earlier than the old claim's). The old claim's period of being true becomes empty. If you do not know the correct contents, `retire` with `was_wrong` |
| No longer true, with nothing to replace it (the thing is gone or was discontinued) | `retire`. Set `valid_to` to the day it stopped being true |
| Recorded by mistake (you wrote a claim unrelated to the research) | Close it with `retire` (say in the reason that it was recorded by mistake). Then use `propose_disposal` to propose deleting, together, the claims from that one round of research, its notes, and the originals cited only by that batch. A person does the deleting, and nothing changes until a person approves it on the approval page. Do not open the approval page yourself or approve on the person's behalf. Give the person the approval page URL from the reply |
| Possibly still true, but you will stop tracking it | `retire`. `valid_to` means "not true from that day on", so if you do not know when it stopped being true, omit it (today is set) and write in the reason "Stopped tracking this; it was not found to be wrong" |

When `remember` is rejected because of a similar claim, read the text of the claim that came back and compare whether it says the same thing as the one you were about to write. Then follow the fix in the rejection message.

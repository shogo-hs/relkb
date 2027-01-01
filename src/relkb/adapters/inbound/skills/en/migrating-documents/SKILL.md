---
name: migrating-documents
description: Read this when you move existing documents (memos, design docs, research notes) into relkb. Walks through deciding for each document whether relkb should hold it, choosing sources, looking for existing claims and entities, checking quotes after you add claims, and tidying up the documents afterward.
---

# Migrating existing documents to relkb

This procedure turns the facts, decisions, and procedures in a document that you can ask "is this still true?" about into claims with sources. For the criteria and writing rules for each claim (what to record, the text, sources and quotes, when to replace), follow skill://writing-claims/SKILL.md. They are not repeated here. This skill only covers what to decide per document and what happens when you add many claims at once.

The user decides which documents to migrate, and whether to delete or rewrite them. Use this procedure on documents the user has decided to migrate.

## 1. Decide for each document

Ask these two questions, then decide with the table.

- Question A: Does the document need to be read through as a document (such as the main body of a design doc, a long procedure, or meeting minutes, which rely on section order, tables, and background)?
- Question B: How many paragraphs meet the conditions in "What to record as a claim" in writing-claims?

| Answer to B | A is "yes" | A is "no" |
|---|---|---|
| None | Do not migrate | Do not migrate |
| Only some paragraphs | Migrate those and keep the document | Migrate those. The user decides what to do with the remaining paragraphs |
| Every paragraph | Migrate everything and keep the document | Migrate everything |

Do not decide by form (whether it is a short memo or a bulleted list). Even for a memo made of short sentences, the answer to B is "none" if they are rules to follow every time or ideas without a source.

- Count a table row or a list item as one paragraph. If a paragraph mixes parts that meet the conditions with parts that do not, record only the parts that do.
- For a list of lessons or rules that says when and from what each one was learned, do not migrate the rules themselves. Record only when and from what each was learned, as claims of kind `lesson`. The answer to B is then "only some paragraphs".
- You can store documents you keep, and documents you use as sources of claims, on the server as notes with `write_doc`. The source can then be `doc:d<number>`, and other machines can also get from the claim to the document. Pass the contents unchanged when you store them, so that quotes copied from the document match lines in the stored one. For how to store and read documents, see skill://keeping-documents/SKILL.md.

## 2. Choose the sources

Sources are what most easily goes wrong when you copy from a document. Claims are rechecked later by reading their sources again, so what you write as the source decides whether that is possible.

| Where the value in the document came from | What to use as the source | Date read (`at`) |
|---|---|---|
| You can read the primary source the document was based on again (a web page, command output, something a person said) | That primary source. Read it again and quote it verbatim | Today |
| The document itself is the primary record (a design doc, a measurement note, meeting minutes) | The number of the document stored on the server (`doc:d<number>`). If you do not store it, the document's location | The date the document says the value was checked. For a decision or an event that has its own date, that date. If there is neither, the date the document was created. If you put today, a value from years ago counts as checked today and never gets the recheck due mark. If you put a past date, the claim usually gets the recheck due mark as soon as it is added |
| You cannot tell where the value in the document came from, and there is no primary source to read again | Do not add it | |

- When a claim whose primary record is a document gets the recheck due mark, do not reread the document. Check the real thing as it is now (measure again, read the code, ask a person), and use `recheck` or `replaces` with the result as the new source. Rereading the document does not change what it says.
- When you add a source with the words of the person who made the decision or gave the feedback (`person:<name>`) to a decision or lesson, the date read is also the day it was decided (the date of the minutes or the document). Use today only if you checked with that person just now. The checked-on date is the latest date read among the sources, so if you put today, the claim counts as checked today even if its other sources have past dates.
- Before you migrate, settle on one way to write locators. `search` finds a source by its locator only when it is written the same way as when it was remembered. These differences make it a different locator: relative or absolute path, with or without `./`, letter case in a path, full-width or half-width characters, `http` or `https`, with or without `www.`, port number, with or without `index.html`, percent-encoding, order of query parameters, and with or without `file://`. When several people or agents share the work, give all of them the same way to write locators (for example, relative paths from one agreed folder).
- Set `valid_from` to the day the fact became true. Do not confuse it with a deadline or planned date in the text (future dates are rejected). If a date in the document is the day the fact began (a release date, the day something was decided, or the day a value was measured, for the measured value itself), put it in `valid_from`. If it is the day someone checked or read a fact that was already true, it is not the day the fact became true. Put that date in the source's `at`, not in `valid_from`, and omit `valid_from` instead of guessing. If the document does not say when it was checked, put the date the document was created in `at`.

## 3. Look for existing claims before you add any

- When you pass a document's location to `search`, claims that have that location as a source come first, followed by other claims that matched the words in the location. Only the claims that have that location as a source decide whether you can skip adding something.
- One call returns 8 claims by default and at most 20 with `limit=20`, and does not show the total. Claims that contain less than half of the query's terms are not matches, and at most 3 of them are listed after the matches. So when you search by locator, look at the line that says where the matches end, and advance `offset`. If the reply says there are more results, advance `offset` and keep reading, and stop once you see a run of claims that do not have that location as a source. To count closed claims too, add `include_closed`.
- Results show only the 3 newest sources of a claim, and the rest become "N more". If a claim shows "N more" and you do not see the location among its sources, check with `history` whether it is there.
- Also call `search` with words for the document's subject, to check whether the same fact was already added from another source. The check for similar claims does not stop the same fact in different wording.

## 4. Use the same entities

- There is no tool that lists entities. When you pass an entity's name as is to `search`, the entity with that name or alias comes back with its definition. A different name does not find it, so also search for spelling variants (such as "Postgres" and "PostgreSQL").
- Entities can only be created when you remember a claim. If you pass an unknown name in `about`, the call is rejected with `unknown_entity`, and entities with similar names come back as candidates.
- There is no way to merge two entities into one. If you create two entities with different names for the same thing, you cannot fix it later. When several people or agents share the work, agree on the names of the shared entities first and give them to everyone, or have one person add one claim about each entity first to create it, and hand out its id.

## 5. Add many claims at once

- Add the facts first, then the decisions and inferences. The reason for a decision may be a fact from another document, so finish the facts of all the documents first instead of going document by document. When you add a decision, pass the ids of the facts it was made for in `based_on`.
- For each kind, add the first claim and check that it is not rejected before you add the rest. The required fields differ by kind (for example, only facts require a recheck interval). If it is rejected, apply the fix for that reason to all the remaining claims before you continue. This keeps every claim from being rejected once for the same reason.

## 6. Check after you add them

- Check that each `quote` appears verbatim in its source. The server compares quotes with the body only for documents stored on the server (`doc:d<number>`) and URLs (a quote that does not match is rejected, and a URL with no original must be fetched with `fetch_doc` first). For everything else (local files, things people said, command output), copying mistakes go in as they are: one character off, a reworded ending, two lines joined into one. `search` results do not show quotes, so read each claim's quotes with `history` and compare them with the source.
- For each document, count the claims that have its location as a source, the way section 3 describes. For a document with 0 claims, check whether you decided "do not migrate" in section 1 or failed to add them.

## 7. Tidy up the documents

- If you stored the document on the server, take the claims that already had the document's location as a source, and add quotes from the same lines of the stored document with `recheck` (use the same date read as the previous source). Then machines that cannot open the local document can also get from the claim to the stored one.
- Edit a document stored on the server with `edit_doc`. To fix the claims in the reply whose quotes no longer match, follow keeping-documents.

Handle local documents (the ones you do not store on the server, and the local copies you keep after storing them) as follows.

- As long as a claim has the document as a source, do not delete the document or the quoted lines. If you do, the claim can no longer be rechecked.
- To avoid keeping the same value as "the current value" in both the document and relkb, add a line near the migrated value in the document: "This is a record as of this version. The current value is in relkb." Do not change the quoted line itself. Delete the value itself only when the source of its claim is not the document (you used a primary source).
- Before you edit a document, pass its location to `search` to collect the claims that have it as a source, read their quotes with `history`, and find the claims that quote the lines you will edit. After the edit, if what the claim says has not changed, use `recheck` to add a source that quotes the edited text. Use the same date read as the previous source (the day the contents were checked). You only changed the wording and did not check the contents again, so do not use today. If the value changed, or was wrong from the start, replace the claim as the table in writing-claims says.
- Confirm with the user before you delete or rewrite a document.

# Testing methodology

This page explains how BiblioHound is tested, what the tests are for, and what they do not cover. The changes in this fork are written with an AI coding tool, so the checks around the code matter more than usual. The numbers are those of version 1.0.0.

## The principle

A fix must be a general rule that works for all books, never a patch for the one book somebody reported.

Early fixes were written for a reported case, passed their own tests, and then failed on real files, because real files are named in ways nobody had thought of. Now a reported book is treated as one example of a class: the rule covers the class, and the tests cover many books of that class.

## The layers

| Layer | What it is for | Tests |
| --- | --- | ---: |
| Unit | One rule or function at a time | 4,053 |
| Contract | How the app talks to library servers, download clients and metadata sources, against recorded or simulated answers | 138 |
| Import corpus | A downloaded file and a request go in; "import" or "hold", with the reason, must come out | 329 |
| Integration | Whole jobs and API calls against a real PostgreSQL database | 2,399 |
| Web unit | Functions of the web app | 22 |
| Mocked browser | Pages in a real browser, with simulated server answers | 161 |
| Live browser | The same browser against a running server, worker and database, with simulated library and download services | 42 |

The unit tests include 173 checks of hand-checked book and release names and 897 generated ones, described next.

## The book-matching tests

A wrong "yes" puts the wrong book in the library. A wrong "no" leaves someone waiting.

The generated tests combine well-known books with the many ways releases are named. These must be accepted for *Magician* by Raymond E. Feist:

- `Feist, Raymond E. - Magician`
- `RE Feist - Magician`
- `Raymond E. Feist - Magician Revised edition (UK)`

These must be refused:

- another book in the series: *Silverthorn* when *Magician* was requested
- a summary: `Frank Herbert - Dune (Summary)` for *Dune*
- a sample or an excerpt
- one part of a book
- the right title by another author
- a collection, when one book was requested

The import corpus works the same way one step later, on the title, authors, identifiers and language inside the file.

Corpus cases the app still gets wrong can be listed as known failures, so that they stay visible. The list may only shrink; the one exception is adding a newly found failure as a case. A listed case that starts passing fails the run until it is taken off. The list once held 24 cases. It is now empty.

## The replay

Tests only contain what somebody thought of. So before every deploy, the candidate build runs read-only against a real database and library and prints what it would do differently.

Several things keep it from changing anything:

- it runs in a separate, temporary container, with a database role that can only read;
- the transaction is read-only, the tool refuses to start if it is not, and it is rolled back at the end;
- library and download folders are mounted read-only;
- no job is queued.

It then checks:

- **Imports:** which finished downloads this build would newly hold, and any error while deciding.
- **Release names:** every release name stored from past searches is judged again and compared with an earlier build. Each changed answer is printed with both reasons.
- **Decided rules:** each rule that was once decided is run by name, through the same code a request uses.
- **Numbers:** every number in the menu is compared with the list it opens.
- **Names and messages:** each status has one name, and messages are written in plain sentences.

A build is not deployed unless nothing is newly held and there are no errors. A person reads the changed answers, because a change can be right or wrong.

## The release steps

1. Build the image. The build stops if the import corpus fails or the database schema differs from the version this fork is based on.
2. Check that the downloaded image has the expected digest.
3. Run the replay.
4. Back up the database.
5. Deploy.
6. Check health, restarts and the log.
7. A person looks at the screens.
8. Keep the previous version noted as the one to go back to.

A public release is one clean commit. Before it is published, it is searched for secrets and private details.

## How a problem becomes a test

A problem is reproduced first, with the data in the state it had when it went wrong. Two fixes once passed their tests and did nothing in practice, because the tests used only fresh records. Then the cause is fixed for the whole class, and the case stays in the tests for good. If a second round of fixes is needed for the same kind of failure, work stops and the design is reconsidered.

## What went wrong

**A build that stopped downloads.** One build raised an error on a single unusual held import, and that error stopped the scheduler for every download. Each held import is now handled on its own, so one failure cannot stop the others. The replay runs the same check and fails on any error.

**Builds rejected at the replay.** One candidate passed its tests but would have refused many correct releases, because it refused a series number whenever the book's place in its series was unknown. Now only a number that contradicts a known place is a reason to refuse. The next candidate was rejected too: a lookup by short title had found the wrong book.

**A check that had only passed by accident.** The rule checks reported success, but they ran on prepared test records. On a real catalog, with incomplete data, two rules failed. The replay now runs those checks on the real records.

For several builds, only parts of the integration suite were run. The next full run had 12 failures, eight of them from outdated tests. It is now run in full before a release.

## What is not covered

- The replay uses one live library, with a small number of users.
- The books are mostly in English, and mostly ebooks.
- Audiobooks have not had the ebook fixes. The older audiobook tests still run.
- Library servers, download clients and book sources are simulated in the automated tests. Real ones are used only in the live library, and not every supported service is used there.
- The replay predicts decisions. It does not download, move files or write to a library.
- The browser tests are run in Chromium only.
- There are no load tests for many users at once.
- Do not assume that a person has reviewed the code line by line.

## Running the tests

[Development](DEVELOPMENT.md) explains the setup and each command. The quickest useful check needs no database:

```sh
uv sync --frozen
uv run pytest tests/unit tests/contracts tests/corpus
```

The integration and live browser tests need an empty PostgreSQL database made for testing.

## A useful bug report

- The version, and the library server you use
- The book: title, author, and its place in a series if it has one
- The full release name or file name, exactly as written
- What happened, with the message the app showed, and what you expected
- For an import: the title and author inside the file, if you can see them

Please leave out passwords, tokens and private addresses.

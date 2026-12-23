# ruff: noqa: E501
"""T39: how the 95% is measured on the matching step.

A broad sample of real books (fiction and nonfiction, many genres, standalones and series,
co-authors, subtitles, articles, punctuation) x the release-name styles seen on indexers
(plain, inverted author, scene dots and groups, brackets, reading-order and list prefixes,
series labels and numbers, MAM and audiobook styles, editions, years, formats). Each book is
measured twice: with the series facts a source gives, and with no series data at all (the
thin-catalog case). Two numbers:

- right release accepted: the name of the requested book is accepted (downloaded);
- wrong release refused: another book's name (same author, a summary, a collection, another
  author's book of the same title, a different part) is refused.

The book's end-to-end rate also needs the search to find a release and the import to land;
those are measured by the replay (accepts, held imports, replay errors), not here.

Run: PYTHONPATH=services python fork/tools/measure.py [--show N]
"""

import sys
from collections import Counter

from app.domain.book_match import Book, Candidate, match

# title, authors, series (name, position) or None, same-author sibling titles, genre
BOOKS = [
    # fantasy
    ("Magician", ["Raymond E. Feist"], ("The Riftwar Saga", "1"), ["Silverthorn", "A Darkness at Sethanon"], "fantasy"),
    ("King of Foxes", ["Raymond E. Feist"], ("Conclave of Shadows", "2"), ["Talon of the Silver Hawk", "Exile's Return"], "fantasy"),
    ("The Name of the Wind", ["Patrick Rothfuss"], ("The Kingkiller Chronicle", "1"), ["The Wise Man's Fear", "The Slow Regard of Silent Things"], "fantasy"),
    ("A Game of Thrones", ["George R. R. Martin"], ("A Song of Ice and Fire", "1"), ["A Clash of Kings", "A Storm of Swords"], "fantasy"),
    ("The Fifth Season", ["N. K. Jemisin"], ("The Broken Earth", "1"), ["The Obelisk Gate", "The Stone Sky"], "fantasy"),
    ("Mistborn: The Final Empire", ["Brandon Sanderson"], ("Mistborn", "1"), ["The Well of Ascension", "The Hero of Ages"], "fantasy"),
    ("Assassin's Apprentice", ["Robin Hobb"], ("Farseer Trilogy", "1"), ["Royal Assassin", "Assassin's Quest"], "fantasy"),
    ("Gardens of the Moon", ["Steven Erikson"], ("Malazan Book of the Fallen", "1"), ["Deadhouse Gates", "Memories of Ice"], "fantasy"),
    ("The Lies of Locke Lamora", ["Scott Lynch"], ("Gentleman Bastard", "1"), ["Red Seas Under Red Skies", "The Republic of Thieves"], "fantasy"),
    ("Small Gods", ["Terry Pratchett"], ("Discworld", "13"), ["Guards! Guards!", "Mort", "Pyramids"], "fantasy"),
    ("Jonathan Strange & Mr Norrell", ["Susanna Clarke"], None, ["Piranesi", "The Ladies of Grace Adieu"], "fantasy"),
    ("Circe", ["Madeline Miller"], None, ["The Song of Achilles", "Galatea"], "fantasy"),
    # science fiction
    ("Leviathan Wakes", ["James S. A. Corey"], ("The Expanse", "1"), ["Caliban's War", "Abaddon's Gate"], "sf"),
    ("We Are Legion (We Are Bob)", ["Dennis E. Taylor"], ("Bobiverse", "1"), ["For We Are Many", "All These Worlds"], "sf"),
    ("Hyperion", ["Dan Simmons"], ("Hyperion Cantos", "1"), ["The Fall of Hyperion", "Endymion"], "sf"),
    ("The Left Hand of Darkness", ["Ursula K. Le Guin"], ("Hainish Cycle", "4"), ["The Dispossessed", "The Word for World Is Forest"], "sf"),
    ("Old Man's War", ["John Scalzi"], ("Old Man's War", "1"), ["The Ghost Brigades", "The Last Colony"], "sf"),
    ("Children of Time", ["Adrian Tchaikovsky"], ("Children of Time", "1"), ["Children of Ruin", "Children of Memory"], "sf"),
    ("The Three-Body Problem", ["Cixin Liu"], ("Remembrance of Earth's Past", "1"), ["The Dark Forest", "Death's End"], "sf"),
    ("Project Hail Mary", ["Andy Weir"], None, ["The Martian", "Artemis"], "sf"),
    ("Neuromancer", ["William Gibson"], ("Sprawl", "1"), ["Count Zero", "Mona Lisa Overdrive"], "sf"),
    ("Recursion", ["Blake Crouch"], None, ["Dark Matter", "Upgrade"], "sf"),
    ("Columbus Day", ["Craig Alanson"], ("Expeditionary Force", "1"), ["SpecOps", "Paradise"], "sf"),
    # mystery and thriller
    ("Murder on the Orient Express", ["Agatha Christie"], ("Hercule Poirot", "10"), ["Death on the Nile", "The A.B.C. Murders"], "mystery"),
    ("And Then There Were None", ["Agatha Christie"], None, ["The Pale Horse", "Endless Night"], "mystery"),
    ("The Big Sleep", ["Raymond Chandler"], ("Philip Marlowe", "1"), ["Farewell, My Lovely", "The Long Goodbye"], "mystery"),
    ("Killing Floor", ["Lee Child"], ("Jack Reacher", "1"), ["Die Trying", "Tripwire"], "thriller"),
    ("The Girl with the Dragon Tattoo", ["Stieg Larsson"], ("Millennium", "1"), ["The Girl Who Played with Fire", "The Girl Who Kicked the Hornet's Nest"], "thriller"),
    ("Gone Girl", ["Gillian Flynn"], None, ["Sharp Objects", "Dark Places"], "thriller"),
    ("In the Woods", ["Tana French"], ("Dublin Murder Squad", "1"), ["The Likeness", "Faithful Place"], "mystery"),
    ("The Cuckoo's Calling", ["Robert Galbraith"], ("Cormoran Strike", "1"), ["The Silkworm", "Career of Evil"], "mystery"),
    ("Still Life", ["Louise Penny"], ("Chief Inspector Gamache", "1"), ["A Fatal Grace", "The Cruelest Month"], "mystery"),
    ("The Thursday Murder Club", ["Richard Osman"], ("Thursday Murder Club", "1"), ["The Man Who Died Twice", "The Bullet That Missed"], "mystery"),
    ("Storm Front", ["Jim Butcher"], ("The Dresden Files", "1"), ["Fool Moon", "Grave Peril"], "fantasy"),
    # horror
    ("The Shining", ["Stephen King"], None, ["Carrie", "Misery", "Doctor Sleep"], "horror"),
    ("Mexican Gothic", ["Silvia Moreno-Garcia"], None, ["Gods of Jade and Shadow", "Velvet Was the Night"], "horror"),
    ("The Haunting of Hill House", ["Shirley Jackson"], None, ["We Have Always Lived in the Castle", "The Lottery"], "horror"),
    # romance
    ("Pride and Prejudice", ["Jane Austen"], None, ["Emma", "Persuasion", "Sense and Sensibility"], "romance"),
    ("Outlander", ["Diana Gabaldon"], ("Outlander", "1"), ["Dragonfly in Amber", "Voyager"], "romance"),
    ("The Hating Game", ["Sally Thorne"], None, ["99 Percent Mine", "Second First Impressions"], "romance"),
    ("Beach Read", ["Emily Henry"], None, ["People We Meet on Vacation", "Book Lovers"], "romance"),
    ("A Court of Thorns and Roses", ["Sarah J. Maas"], ("A Court of Thorns and Roses", "1"), ["A Court of Mist and Fury", "A Court of Wings and Ruin"], "romance"),
    # literary and classics
    ("The Remains of the Day", ["Kazuo Ishiguro"], None, ["Never Let Me Go", "Klara and the Sun"], "literary"),
    ("Beloved", ["Toni Morrison"], None, ["Song of Solomon", "The Bluest Eye"], "literary"),
    ("One Hundred Years of Solitude", ["Gabriel García Márquez"], None, ["Love in the Time of Cholera", "Chronicle of a Death Foretold"], "literary"),
    ("Wolf Hall", ["Hilary Mantel"], ("Thomas Cromwell", "1"), ["Bring Up the Bodies", "The Mirror & the Light"], "literary"),
    ("The Time Machine", ["H. G. Wells"], None, ["The Invisible Man", "The War of the Worlds"], "classic"),
    ("Frankenstein", ["Mary Shelley"], None, ["The Last Man", "Mathilda"], "classic"),
    ("Moby-Dick", ["Herman Melville"], None, ["Billy Budd", "Bartleby, the Scrivener"], "classic"),
    ("The Great Gatsby", ["F. Scott Fitzgerald"], None, ["Tender Is the Night", "This Side of Paradise"], "classic"),
    ("Lessons in Chemistry", ["Bonnie Garmus"], None, [], "literary"),
    ("James", ["Percival Everett"], None, ["Erasure", "The Trees"], "literary"),
    # young adult and children
    ("The Hunger Games", ["Suzanne Collins"], ("The Hunger Games", "1"), ["Catching Fire", "Mockingjay"], "ya"),
    ("Harry Potter and the Prisoner of Azkaban", ["J. K. Rowling"], ("Harry Potter", "3"), ["Harry Potter and the Chamber of Secrets", "Harry Potter and the Goblet of Fire"], "ya"),
    ("The Lightning Thief", ["Rick Riordan"], ("Percy Jackson and the Olympians", "1"), ["The Sea of Monsters", "The Titan's Curse"], "ya"),
    ("Holes", ["Louis Sachar"], None, ["Small Steps", "Fuzzy Mud"], "children"),
    # history
    ("SPQR: A History of Ancient Rome", ["Mary Beard"], None, ["Women & Power", "Emperor of Rome"], "history"),
    ("The Guns of August", ["Barbara W. Tuchman"], None, ["A Distant Mirror", "The March of Folly"], "history"),
    ("Team of Rivals", ["Doris Kearns Goodwin"], None, ["No Ordinary Time", "Leadership in Turbulent Times"], "history"),
    ("The Rise and Fall of the Third Reich", ["William L. Shirer"], None, ["Berlin Diary", "The Collapse of the Third Republic"], "history"),
    ("Sapiens: A Brief History of Humankind", ["Yuval Noah Harari"], None, ["Homo Deus", "21 Lessons for the 21st Century"], "history"),
    # science
    ("A Brief History of Time", ["Stephen Hawking"], None, ["The Universe in a Nutshell", "Brief Answers to the Big Questions"], "science"),
    ("The Selfish Gene", ["Richard Dawkins"], None, ["The Blind Watchmaker", "The God Delusion"], "science"),
    ("The Gene: An Intimate History", ["Siddhartha Mukherjee"], None, ["The Emperor of All Maladies", "The Song of the Cell"], "science"),
    ("Cosmos", ["Carl Sagan"], None, ["Pale Blue Dot", "Contact"], "science"),
    ("The Immortal Life of Henrietta Lacks", ["Rebecca Skloot"], None, [], "science"),
    # self-help, business, psychology
    ("Atomic Habits", ["James Clear"], None, [], "self-help"),
    ("Thinking, Fast and Slow", ["Daniel Kahneman"], None, ["Noise"], "psychology"),
    ("The 7 Habits of Highly Effective People", ["Stephen R. Covey"], None, ["The 8th Habit", "First Things First"], "self-help"),
    ("Deep Work", ["Cal Newport"], None, ["Digital Minimalism", "So Good They Can't Ignore You"], "business"),
    ("Good to Great", ["Jim Collins"], None, ["Built to Last", "How the Mighty Fall"], "business"),
    ("The Lean Startup", ["Eric Ries"], None, ["The Startup Way"], "business"),
    ("Quiet", ["Susan Cain"], None, ["Bittersweet"], "psychology"),
    # memoir and biography
    ("Educated", ["Tara Westover"], None, [], "memoir"),
    ("Born a Crime", ["Trevor Noah"], None, ["Into the Uncut Grass"], "memoir"),
    ("Steve Jobs", ["Walter Isaacson"], None, ["Leonardo da Vinci", "Einstein", "Elon Musk"], "biography"),
    ("Becoming", ["Michelle Obama"], None, ["The Light We Carry"], "memoir"),
    ("Into the Wild", ["Jon Krakauer"], None, ["Into Thin Air", "Under the Banner of Heaven"], "memoir"),
    # food, travel, essays, true crime
    ("Salt, Fat, Acid, Heat", ["Samin Nosrat"], None, [], "food"),
    ("Kitchen Confidential", ["Anthony Bourdain"], None, ["A Cook's Tour", "Medium Raw"], "food"),
    ("A Walk in the Woods", ["Bill Bryson"], None, ["Notes from a Small Island", "A Short History of Nearly Everything"], "travel"),
    ("In Cold Blood", ["Truman Capote"], None, ["Breakfast at Tiffany's", "Other Voices, Other Rooms"], "true crime"),
    ("Slouching Towards Bethlehem", ["Joan Didion"], None, ["The White Album", "The Year of Magical Thinking"], "essays"),
    # co-authored
    ("Good Omens", ["Terry Pratchett", "Neil Gaiman"], None, ["Small Gods", "American Gods"], "fantasy"),
    ("Honoured Enemy", ["Raymond E. Feist", "William R. Forstchen"], ("Legends of the Riftwar", "1"), ["Murder in LaMut", "Jimmy the Hand"], "fantasy"),
    ("Freakonomics", ["Steven D. Levitt", "Stephen J. Dubner"], None, ["SuperFreakonomics", "Think Like a Freak"], "economics"),
]  # fmt: skip


def _forms(author):
    parts = author.replace(".", "").split()
    return {
        "a": author,
        "plain": " ".join(parts),
        "last_first": f"{parts[-1]}, {' '.join(parts[:-1])}",
        "dashed": "-".join(parts),
        "dotted_a": ".".join(parts),
        "last": parts[-1],
    }


def _compact(author):
    """'J. R. R. Tolkien' -> 'JRR Tolkien' when every given name is an initial."""
    parts = author.split()
    given = [p.strip(".") for p in parts[:-1]]
    if not given or any(len(g) > 1 for g in given):
        return author
    return "".join(given) + " " + parts[-1]


def _main(title):
    return title.split(":")[0].split(" (")[0]


ACCEPT = [  # (style family, layout)
    ("plain", "{a} - {t}"),
    ("plain", "{t} - {a}"),
    ("plain", "{t} by {a}"),
    ("inverted author", "{last_first} - {t}"),
    ("inverted author", "{last_first} - {t} (epub)"),
    ("dashed author", "{dashed} {t}"),
    ("scene", "{dotted_a}.{dotted_t}.2019.RETAIL.EPUB.eBook-GRP"),
    ("scene", "{dotted_t}.{dotted_a}.Unabridged.Audiobook.MP3-GRP"),
    ("year and format", "{a} - {t} (2014) [EPUB]"),
    ("year and format", "{t} ({y}) - {a} [retail] [azw3]"),
    ("edition", "{a} - {t} (Anniversary Edition)"),
    ("edition", "{a} - {t} Revised edition (UK)"),
    ("audiobook", "{t} [Unabridged] {plain} m4b"),
    ("audiobook", "{a} - {t} read by Steven Pacey"),
    ("audiobook", "{a} | {t} | 2019 | MP3 64kbps"),
    ("mam", "{t} by {a} [ENG / EPUB]"),
    ("prefix", "01 - {a} - {t}"),
    ("prefix", "12. {t} - {a}"),
    ("prefix", "[031 {a} - {t}]"),
    ("lowercase", "{lower_a} - {lower_t}"),
    ("underscores", "{under_a}_-_{under_t}"),
    ("short title", "{a} - {main} (epub)"),
    ("short title", "{main} by {a} [retail]"),
    ("and/ampersand", "{a} - {amp_t}"),
    ("no punctuation", "{a} - {bare_t}"),
    ("compact initials", "{compact_a} - {t}"),
    ("narrator", "{t} - {a} - Narrated by Ray Porter [M4B]"),
    ("double author form", "{a} - {t} - {a} (2014)"),
]
ACCEPT_SERIES = [
    ("series label", "{a} - {s} {n} - {t}"),
    ("series label", "{dashed} {s} {t}"),
    ("series label", "{a} - [{s} {n2}] - {t} (epub)"),
    ("series label", "{t} ({s}, Book {n}) - {a}"),
    ("series label", "{t} ({s} #{n}) by {a}"),
    ("series label", "{a} - {s} Book {n} - {t}"),
    ("series label", "{a} - {t}: {s}, Book {n}"),
    ("reading order", "[07 {s} {n2}] {t} - {a}"),
    ("reading order", "20. {s} {n2} - {t} - {a}"),
    ("reading order", "{a} - 003 - {s} {n} - {t}"),
    ("series label", "{a} - {s} - {n} - {t}"),
]
REFUSE = [  # (kind, layout)
    ("same author, other book", "{a} - {sib}"),
    ("same author, other book", "{sib} ({y}) - {a} [EPUB]"),
    ("summary", "Summary of {t} by {a}"),
    ("summary", "{t} - {a} | Summary & Analysis"),
    ("workbook", "{a} - {t} Workbook"),
    ("study guide", "Study Guide: {t} by {a} (SuperSummary)"),
    ("collection", "{a} - Complete Collection (12 books)"),
    ("collection", "{a} - Box Set Books 1-3"),
    ("another author", "{t} - Stephen Kingsley"),
    ("part", "{a} - {t} Part 2 of 3"),
    ("adaptation", "{t}: The Graphic Novel - {a}"),
]
REFUSE_SERIES = [
    ("contradicting number", "{a} - {s} Book {n_other} - {t}"),
    ("series box set", "{a} - {s} Books 1-3"),
]


def book_cases(title, authors, series, sibs, genre, books=None):
    """Every release name for one book: (genre, facts, family, Book, name, expected).
    ``series`` is what release names state (the true series); ``books`` maps a facts label
    to the Book the matcher decides on (default: with the series, and with none)."""
    out = []
    f = _forms(authors[0])
    t = title
    v = {
        **f, "t": t, "y": "2014", "dotted_t": t.replace(" ", ".").replace(":", ""),
        "lower_a": f["a"].lower(), "lower_t": t.lower(),
        "under_a": f["plain"].replace(" ", "_"), "under_t": t.replace(" ", "_"),
        "main": _main(t),
        "amp_t": t.replace(" & ", " and ") if "&" in t else t.replace(" and ", " & "),
        "bare_t": "".join(c for c in t if c.isalnum() or c in " -"),
        "compact_a": _compact(f["a"]),
    }  # fmt: skip
    books = books or {
        "with series data": Book(t, authors, series=[series] if series else [], siblings=sibs),
        "no series data": Book(t, authors, siblings=sibs),
    }
    for facts, book in books.items():
        knows = bool(series) and any(
            _main(n).lower() == _main(series[0]).lower() and p for n, p in book.series
        )
        for family, layout in ACCEPT:
            out.append((genre, facts, family, book, layout.format(**v), True))
        if series:
            s, n = series
            sv = {**v, "s": s, "n": n, "n2": f"{int(float(n)):02d}",
                  "n_other": str(int(float(n)) + 1)}  # fmt: skip
            for family, layout in ACCEPT_SERIES:
                out.append((genre, facts, family, book, layout.format(**sv), True))
            if knows:
                for kind, layout in REFUSE_SERIES:
                    out.append((genre, facts, kind, book, layout.format(**sv), False))
            else:  # no position known: the series box set is still refused
                out.append(
                    (genre, facts, "series box set", book, f"{f['a']} - {s} Books 1-3", False)
                )
        for kind, layout in REFUSE:
            if "{sib}" in layout:
                for sib in sibs[:2]:
                    out.append((genre, facts, kind, book, layout.format(sib=sib, **v), False))
            else:
                out.append((genre, facts, kind, book, layout.format(**v), False))
    return out


def cases():
    out = []
    for title, authors, series, sibs, genre in BOOKS:
        out.extend(book_cases(title, authors, series, sibs, genre))
    return out


def run(show=0):
    rows = cases()
    tally = Counter()
    misses = []
    for genre, facts, family, book, name, expected in rows:
        verdict = match(Candidate(name), book, languages=False)
        ok = verdict.accepted is expected
        side = "right" if expected else "wrong"
        tally[(side, facts, ok)] += 1
        tally[(side, "family:" + family, ok)] += 1
        tally[(side, "genre:" + genre, ok)] += 1
        if not ok:
            misses.append((side, facts, family, book.title, name, verdict.reason))
    print(f"{len(BOOKS)} books, {len({r[0] for r in rows})} genres, {len(rows)} release names")
    for side, label in (("right", "right release accepted"), ("wrong", "wrong release refused")):
        for facts in ("with series data", "no series data"):
            good, bad = tally[(side, facts, True)], tally[(side, facts, False)]
            print(
                f"  {label} ({facts}): {good} of {good + bad} = {100 * good / max(good + bad, 1):.1f}%"
            )
    print("  by style or kind (misses only):")
    for key in sorted({k[1] for k in tally if k[1].startswith(("family:", "genre:"))}):
        for side in ("right", "wrong"):
            bad = tally[(side, key, False)]
            if bad:
                good = tally[(side, key, True)]
                print(f"    {side} {key[key.index(':') + 1 :]}: {bad} missed of {good + bad}")
    for row in misses[:show]:
        print("    MISS", row)
    return tally, misses


if __name__ == "__main__":
    show = int(sys.argv[sys.argv.index("--show") + 1]) if "--show" in sys.argv else 0
    run(show)

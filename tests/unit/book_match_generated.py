# ruff: noqa: E501
"""T35 generated corpus (12-11: a wide variety of books and names, not only live cases).

Public books x release-name layouts that must be ACCEPTED (extra words around the title:
author forms, series prefixes with and without numbers, editions, publishers, co-authors,
narrators, formats, years, separators), each with and without catalog series data, plus
counter-cases that must be REFUSED (another catalog title, an unknown subtitle, works by
others built on the book, a summary, another author, a collection). Facts are public
bibliography.
"""

from app.domain.book_match import Book, Candidate, match

# title, authors, series (name, position) or None, same-author sibling titles
BOOKS = [
    ("Magician", ["Raymond E. Feist"], ("The Riftwar Saga", "1"), ["Silverthorn", "A Darkness at Sethanon"]),
    ("Talon of the Silver Hawk", ["Raymond E. Feist"], ("Conclave of Shadows", "1"), ["King of Foxes", "Exile's Return"]),
    ("Leviathan Wakes", ["James S. A. Corey"], ("The Expanse", "1"), ["Caliban's War", "Abaddon's Gate"]),
    ("Storm Front", ["Jim Butcher"], ("The Dresden Files", "1"), ["Fool Moon", "Grave Peril"]),
    ("The Eye of the World", ["Robert Jordan"], ("The Wheel of Time", "1"), ["The Great Hunt", "The Dragon Reborn"]),
    ("The Way of Kings", ["Brandon Sanderson"], ("The Stormlight Archive", "1"), ["Words of Radiance", "Oathbringer"]),
    ("Murder on the Orient Express", ["Agatha Christie"], ("Hercule Poirot", "10"), ["Death on the Nile", "The A.B.C. Murders"]),
    ("Golden Son", ["Pierce Brown"], ("Red Rising Saga", "2"), ["Red Rising", "Morning Star"]),
    ("Project Hail Mary", ["Andy Weir"], None, ["The Martian", "Artemis"]),
    ("Pride and Prejudice", ["Jane Austen"], None, ["Emma", "Persuasion"]),
    ("The Time Machine", ["H. G. Wells"], None, ["The Invisible Man", "The War of the Worlds"]),
    ("Gone Girl", ["Gillian Flynn"], None, ["Sharp Objects", "Dark Places"]),
    ("The Hobbit", ["J. R. R. Tolkien"], None, ["The Silmarillion", "The Fellowship of the Ring"]),
    ("James", ["Percival Everett"], None, ["Erasure", "The Trees"]),
    ("Krondor", ["Raymond E. Feist"], None, ["Krondor: The Betrayal", "Krondor: The Assassins", "Rage of a Demon King"]),
    ("Dune", ["Frank Herbert"], ("Dune", "1"), ["Dune Messiah", "Children of Dune", "God Emperor of Dune"]),
    ("Honoured Enemy", ["Raymond E. Feist", "William R. Forstchen"], ("Legends of the Riftwar", "1"), ["Murder in LaMut", "Jimmy the Hand"]),
]  # fmt: skip


def _forms(author):
    parts = author.replace(".", "").split()
    first, last = parts[0], parts[-1]
    return {
        "full": author,
        "plain": " ".join(parts),
        "last_first": f"{last}, {' '.join(parts[:-1])}",
        "dashed": "-".join(parts),
        "last": last,
        "first": first,
    }


ACCEPT = [
    "{a} - {t}",
    "{t} - {a}",
    "{t} by {a}",
    "{a} - {t} ({y}) [EPUB]",
    "{last_first} - {t}",
    "{dashed} {t}",
    "{a} - {t} Revised edition (UK)",
    "{a} - {t} Signet Classics edition",
    "{a} - {t} 25th Anniversary Edition",
    "{t} [Unabridged] {plain} m4b",
    "{t} - {a} read by Steven Pacey",
    "{a} - {t} and William R Forstchen",
    "{plain}.{dotted}.epub",
    "{t} ({y}) - {a} [retail]",
    "{a} - {t} (Penguin Classics)",
    "{a} | {t} | 2019 | MP3 64kbps",
    "{a} - {t}: A Novel",
]
ACCEPT_SERIES = [
    "{a} - {s} {n} - {t}",
    "{dashed} {s} {t}",
    "{a} {s} {t}",
    "[{s} {n2}] {t} - {a}",
    "{t} ({s}, Book {n}) - {a}",
    "{a} - {s} Book {n} - {t}",
    "{a} - {t}: {s}, Book {n}",
]
EXTRA_REFUSE = [  # the title occurs twice, once as part of another book's name
    ("Dune", "Dune Messiah (Dune 2) - Frank Herbert"),
    ("Dune", "Frank Herbert - Dune Messiah - Dune Chronicles"),
    ("Krondor", "Raymond E. Feist - Krondor: The Betrayal (Krondor)"),
]
REFUSE = [
    ("{a} - {sib}", "another catalog title"),
    ("{a} - {t}: The Return of the King of Shadows", "an unknown subtitle"),
    ("{a} - Summary of {t}", "a summary"),
    ("Stories Inspired by {last}'s {t}", "works by others"),
    ("{t}: The Graphic Novel - {a}", "a graphic adaptation"),
    ("{t} Retold for Children - {a}", "a retelling"),
    ("{t} - Stephen King", "another author"),
    ("{a} - {t} Workbook", "a workbook"),
]


def cases():
    out = []
    for title, authors, series, sibs in BOOKS:
        f = _forms(authors[0])
        values = {
            "t": title,
            "a": f["full"],
            "dotted": title.replace(" ", "."),
            "y": "2014",
            **{k: v for k, v in f.items() if k != "full"},
        }
        with_series = Book(title, authors, series=[series] if series else [], siblings=sibs)
        without = Book(title, authors, siblings=sibs)
        for layout in ACCEPT:
            name = layout.format(**values)
            out += [(with_series, name, True), (without, name, True)]
        if series:
            s, n = series
            sv = {**values, "s": s, "n": n, "n2": f"{int(n):02d}"}
            for layout in ACCEPT_SERIES:
                name = layout.format(**sv)
                # T38 (reverses T36): words between the author and the
                # title are a series label by the name's shape, even when the catalog does not
                # know the series. Numbered layouts are accepted as this book; without a known
                # position the number is left unconfirmed (not downloaded automatically).
                out += [(with_series, name, True), (without, name, True)]
            out.append((with_series, f"{f['full']} - {s} Book {int(n) + 1} - {title}", False))
            out.append((with_series, f"{f['full']} - {s} Books 1-3", False))
        for layout, _why in REFUSE:
            if "{sib}" in layout:
                for sib in sibs:
                    out.append((with_series, layout.format(sib=sib, **values), False))
            else:
                out.append((with_series, layout.format(**values), False))
    books = {}
    for title, authors, series, sibs in BOOKS:
        books[title] = Book(title, authors, series=[series] if series else [], siblings=sibs)
    out += [(books[t], name, False) for t, name in EXTRA_REFUSE]
    return out


def run():
    wrong = []
    all_cases = cases()
    for book, name, expected in all_cases:
        v = match(Candidate(name), book)
        if v.accepted is not expected:
            wrong.append((book.title, bool(book.series), name, expected, v.reason))
    print(f"{len(all_cases) - len(wrong)} of {len(all_cases)} generated cases as expected")
    for row in wrong:
        print("  DIFF", row)
    return wrong


if __name__ == "__main__":
    run()

# ruff: noqa: E501
"""Run the prototype over the labelled release names.

Sources: tests/corpus/test_release_names.py (names from earlier replays), the upstream
Project Hail Mary indexer fixtures, and patterns reported against test.26. Catalog
facts (series, positions, sibling titles) are public bibliography. Prints accuracy and
every disagreement.
"""

from app.domain.book_match import Book, Candidate, match

FEIST = ["Raymond E. Feist"]
RIFT = [
    "Magician", "Silverthorn", "A Darkness at Sethanon", "Prince of the Blood",
    "The King's Buccaneer", "Shadow of a Dark Queen", "Rise of a Merchant Prince",
    "Rage of a Demon King", "Shards of a Broken Crown", "Talon of the Silver Hawk",
    "King of Foxes", "Exile's Return", "Flight of the Nighthawks", "Into a Dark Realm",
    "Wrath of a Mad God", "Rides a Dread Legion", "At the Gates of Darkness",
    "A Kingdom Besieged", "A Crown Imperilled", "Magician's End", "King of Ashes",
    "Queen of Storms", "Krondor: The Betrayal", "Krondor: The Assassins",
    "Krondor: Tear of the Gods", "Honoured Enemy", "Murder in LaMut", "Jimmy the Hand",
    "Daughter of the Empire", "Servant of the Empire", "Mistress of the Empire",
]  # fmt: skip


def feist(title, series=(), **kw):
    sib = [t for t in RIFT if t != title]
    return Book(title, kw.pop("authors", FEIST), list(series), siblings=sib, language="en", **kw)


MID = feist(
    "Midkemia",
    authors=["Raymond E. Feist", "Stephen Abrams"],
    identifiers={"9780765337467"},
    alternate_titles=["Midkemia: The Chronicles of Pug"],  # an edition's full title
)
MID_BARE = feist("Midkemia", authors=["Raymond E. Feist", "Stephen Abrams"])
CROWN = feist("A Crown Imperilled", [("Chaoswar Saga", "2")])
FOXES = feist("King of Foxes", [("Conclave of Shadows", "2")])
LEGION_D = feist("Rides a Dread Legion", [("Demonwar Saga", "1")])
NIGHTHAWKS = feist("Flight of the Nighthawks", [("Darkwar Saga", "1")])
ASHES = feist("King of Ashes", [("Firemane Saga", "1")])
SERP = feist("The Serpentwar Saga", is_collection=True)
SERP_CAT = Book(
    "The Serpentwar Saga", FEIST, [], language="en", is_collection=True,
    siblings=[*(t for t in RIFT if t != "The Serpentwar Saga"),
              "The Serpentwar Saga 4-Book Bundle"],
)  # fmt: skip
KRONDOR = feist(
    "Krondor", alternate_titles=["Krondor: Tear of the Gods"]
)  # 12-20: the catalog record
BETRAYAL = feist("Krondor: The Betrayal", [("Riftwar Legacy", "1")])
BOBS = ["We Are Legion (We Are Bob)", "For We Are Many", "All These Worlds",
        "Heaven's River", "Not Till We Are Lost", "The Infinite Extent"]  # fmt: skip


def bob(title, pos):
    sib = [t for t in BOBS if t != title]
    return Book(title, ["Dennis E. Taylor"], [("Bobiverse", pos)], siblings=sib, language="en")


LEGION, EXTENT, RIVER = bob(BOBS[0], "1"), bob(BOBS[5], "6"), bob(BOBS[3], "4")
CHRISTIE = Book("And Then There Were None", ["Agatha Christie"], language="en")
JAMES = Book("James", ["Percival Everett"], language="en")
PHM = Book("Project Hail Mary", ["Andy Weir"], siblings=["The Martian", "Artemis"])

A, R = True, False
CASES = [
    # The test.26 patterns (right books, refused by test.26)
    (LEGION, "Dennis E. Taylor - We Are Legion (We Are Bob) [ENG / EPUB]", A),
    (LEGION, "We Are Legion (We Are Bob) - Dennis E Taylor (epub)", A),
    (LEGION_D, "Raymond E Feist - Demonwar Saga - 01 - Rides A Dread Legion (epub)", A),
    (FOXES, "Raymond E Feist - Conclave Of Shadows - 2 - King Of Foxes", A),
    (FOXES, "Raymond E Feist - Riftwar - Conclave of Shadows 02 - King of Foxes", A),
    (ASHES, "King of Ashes - Feist, Raymond E - The Firemane Saga 01 - King of Ashes", A),
    (CHRISTIE, "Agatha Christie [01.00] And Then There Were None", A),
    (FOXES, Candidate("King of Foxes", authors=["Raymond E. Feist"]), A),  # MAM credit
    (NIGHTHAWKS, "Raymond-E-Feist The Darkwar Saga 01 - Flight of the Nighthawks", A),
    # wrong-book controls
    (KRONDOR, "Raymond E Feist - Krondor- Tear of the Gods (epub)", A),  # 12-20 correction
    (KRONDOR, "Raymond E Feist - Krondor: The Betrayal", R),
    (BETRAYAL, "Raymond E Feist - Krondor- Tear of the Gods (epub)", R),
    (BETRAYAL, "Raymond E Feist - Krondor - The Betrayal (epub)", A),
    (FOXES, "Raymond E Feist - Conclave Of Shadows - 3 - Exile's Return", R),
    (FOXES, "Conclave Of Shadows - 1 - King of Foxes", R),  # test.35: #2 saved
    (FOXES, "Raymond E Feist - Conclave Of Shadows - 1 - King of Foxes", R),
    (LEGION_D, "Raymond E Feist - Demonwar Saga 01-02 - Rides a Dread Legion", R),
    (CROWN, "Raymond E Feist - [Chaoswar Saga 01] - A Kingdom Besieged (epub)", R),
    (CROWN, "A Crown Imperilled (Part 1 of 3) - Raymond E Feist", R),
    (CROWN, "Feist - A Crown Imperilled", R),
    (CROWN, "A Crown Imperilled - Stephen King", R),
    (CROWN, "Raymond E Feist - Ein Kronprinz in Gefahr - A Crown Imperilled German", R),
    (FOXES, "Raymond E Feist - Conclave of Shadows Omnibus", R),
    (EXTENT, "Dennis E Taylor - [Bobiverse 04] - Heaven's River (epub)", R),
    (EXTENT, "The Infinite Extent (Bobiverse, Book 5) by Dennis E. Taylor 2024 [EPUB]", R),
    (EXTENT, "Dennis E Taylor - [Bobiverse 01-06] - The Infinite Extent (epub)", R),
    (JAMES, "Roald Dahl - James and the Giant Peach (epub)", R),
    (JAMES, "Henry James - The Turn of the Screw", R),
    (MID, "Midkemia - Stephen Abrams", R),  # co-author alone, no ISBN
    (MID, Candidate("Midkemia - Stephen Abrams", identifiers={"9780765337467"}), A),
    # The maintainer's earlier replay names (corpus)
    (
        MID,
        "Raymond E Feist - [Riftwar] - Midkemia- The Chronicles of Pug - Stephen Abrams (v5.0) (epub)",
        A,
    ),  # noqa: E501
    (MID, "Midkemia: The Cronicles of Pug (Riftwar) by Raymond E. Feist 2013 [EPUB] [Retail]", R),
    (
        MID_BARE,
        "Raymond E Feist - [Riftwar] - Midkemia- The Chronicles of Pug - Stephen Abrams (v5.0) (epub)",
        R,
    ),  # noqa: E501
    (EXTENT, "Dennis E Taylor - [Bobiverse 06] - The Infinite Extent (epub)", A),
    (EXTENT, "The Infinite Extent (Bobiverse, Book 6) by Dennis E. Taylor 2024 [EPUB]", A),
    (RIVER, "Dennis E Taylor - [Bobiverse 04] - Heaven's River (epub)", A),
    (CROWN, "Raymond E Feist - [10 Chaoswar Saga 02] - A Crown Imperilled (epub)", A),
    (CROWN, "Feist, Raymond E. - Chaoswar 02 A Crown Imperilled", A),
    (CROWN, "Raymond.E.Feist-A.Crown.Imperilled.2012.RETAIL.EPUB-LiBRiCiDE", A),
    (SERP, "The Serpentwar Saga (The Serpentwar Saga, Books 1-4) by Raymond E. Feist", A),
    # T41: the catalog has a separate record titled as the bundle,
    # so the bundle release is that collection record, never this one.
    (SERP_CAT, "The Serpentwar Saga 4-book Bundle by Raymond E. Feist [EPUB]", R),
    (
        feist("Shadow of a Dark Queen", [("Serpentwar Saga", "1")]),
        "The Serpentwar Saga (The Serpentwar Saga, Books 1-4) by Raymond E. Feist",
        R,
    ),
    (JAMES, "Percival Everett - James (2024) [EPUB]", A),
    (JAMES, "James by Percival Everett", A),
    # upstream Project Hail Mary fixtures (identity: corroborated = A, possible = R)
    (PHM, "[M4B] Andy Weir-Project Hail Mary", A),
    (PHM, "Project.Hail.Mary.by.Andy.Weir", A),
    (PHM, "Andy Weir - Project Hail Mary (retail) (m4b)", A),
    (PHM, "Andy Weir - Project Hail Mary (summary) (m4b)", R),
    (PHM, "Andy Weir - Project Hail Mary (part 1 of 2) (m4b)", R),
    (PHM, "Andy Weir - Project Hail Mary.part01.rar", R),
    (PHM, "Andy Weir - Project Hail Mary and The Martian", R),
    (PHM, "Andy Weir - Project Hail Mary sample", R),
]


# Hand checks of the test.28 and test.29 samples (2026-12-20): permanent fixtures.
# Catalog facts as a real catalog stores them: series collections are catalog records of their own.
def rec(title, authors, sibs=(), **kw):
    return Book(title, authors, siblings=list(sibs), **{"language": "en", **kw})


RR = ["Red Rising", "Golden Son", "Morning Star", "Iron Gold", "Dark Age", "Light Bringer"]
EF = ["Expeditionary force", "Columbus Day", "SpecOps", "Paradise", "Critical Mass"]
FEIST_SAGAS = ["The Serpentwar Saga", "The Darkwar Saga"]
ALANSON, BROWN = ["Craig Alanson"], ["Pierce Brown"]


def sib(title, pool, extra=()):
    return [t for t in [*pool, *extra] if t != title]


HAND_CHECKED = [
    # test.28: MAM title-only names, MAM author field (wrong rejects in test.28)
    (rec("Queen of Storms", FEIST), Candidate("Queen of Storms", ["Raymond E. Feist"]), A),
    (
        rec("The Island of Dr. Moreau", ["H. G. Wells"]),
        Candidate("The Island of Dr. Moreau", ["H.G. Wells"]),
        A,
    ),
    (
        rec("Heaven's River", ["Dennis E. Taylor"]),
        Candidate("Heaven's River", ["Dennis E. Taylor"]),
        A,
    ),
    # test.28: wrong accepts
    (KRONDOR, "Raymond E Feist - [05 Riftwar Legacy 01] - Krondor-The Betrayal (mobi)", R),
    (KRONDOR, "Feist, Raymond - Krondor Saga 03 - Die Traenen der Goetter", R),
    (MID, "Feist, Raymond - Die Erben von Midkemia 2 - Der Koenig der Fuechse", R),
    (
        feist("The Darkwar Saga", is_collection=True),
        "22. Darkwar Saga 01 Flight of the Nighth - Raymond E. Feist",
        R,
    ),
    # test.29: wrong book (accepted by test.29)
    # Corrected at test.31: the catalog's 'Krondor' IS Tear of the Gods (its editions say so)
    (
        rec(
            "Krondor",
            FEIST,
            [t for t in RIFT if t != "Krondor: Tear of the Gods"],
            alternate_titles=["Krondor: Tear of the Gods"],
        ),
        "Raymond E Feist - Krondor- Tear of the Gods (retail) (epub)",
        A,
    ),
    (
        rec(
            "Krondor",
            FEIST,
            [t for t in RIFT if t != "Krondor: Tear of the Gods"],
            alternate_titles=["Krondor: Tear of the Gods"],
        ),
        "Feist Raymond E -Krondor Tear of the Gods",
        A,
    ),
    (
        rec(
            "Krondor",
            FEIST,
            [t for t in RIFT if t != "Krondor: Tear of the Gods"],
            alternate_titles=["Krondor: Tear of the Gods"],
        ),
        "Raymond E Feist - [05 Riftwar Legacy 01] - Krondor-The Betrayal (mobi)",
        R,
    ),
    (
        rec(
            "Krondor",
            FEIST,
            [t for t in RIFT if t != "Krondor: Tear of the Gods"],
            alternate_titles=["Krondor: Tear of the Gods"],
        ),
        "Raymond E Feist - Krondor- The Assassins (epub)",
        R,
    ),
    (
        rec(
            "Krondor",
            FEIST,
            [t for t in RIFT if t != "Krondor: Tear of the Gods"],
            alternate_titles=["Krondor: Tear of the Gods"],
        ),
        "Raymond E Feist - [05 Riftwar Legacy 04] - Jimmy and the Crawler (epub)",
        R,
    ),
    # a bare 'Krondor' record with no such edition: the continuation is another book
    # test.29: names accepted only by test.26, right (series labels)
    (
        rec("Morning Star", BROWN, sib("Morning Star", RR)),
        "Pierce Brown - [Red Rising 03] - Morning Star (epub)",
        A,
    ),
    (
        rec("Morning Star", BROWN, sib("Morning Star", RR)),
        "Brown, Pierce - Red Rising 03 - Morning Star (Retail)",
        A,
    ),
    (
        rec("Dark Age", BROWN, sib("Dark Age", RR)),
        "Pierce Brown - [Red Rising 05] - Dark Age (epub)",
        A,
    ),
    (
        rec("Paradise", ALANSON, sib("Paradise", EF)),
        "Craig Alanson - [Expeditionary Force 03] - Paradise (mobi)",
        A,
    ),
    (
        rec("Critical Mass", ALANSON, sib("Critical Mass", EF)),
        "Craig Alanson - [Expeditionary Force 10] - Critical Mass (epub)",
        A,
    ),
    (
        rec("SpecOps", ALANSON, sib("SpecOps", EF)),
        "SpecOps (Expeditionary Force, Book 2) by Craig Alanson 2016 [AZW3] [Retail]",
        A,
    ),
    (
        rec("Rage of a Demon King", FEIST, sib("x", RIFT, FEIST_SAGAS)),
        "Raymond E Feist - [04 Serpentwar Saga 03] - Rage of a Demon King (US) (retail) (epub)",
        A,
    ),
    (
        rec(
            "Rise of a Merchant Prince", FEIST, sib("Rise of a Merchant Prince", RIFT, FEIST_SAGAS)
        ),
        "Raymond E Feist - [04 Serpentwar Saga 02] - Rise of a Merchant Prince (US) (retail) (epub)",
        A,
    ),  # noqa: E501
    (
        rec("Into a Dark Realm", FEIST, sib("Into a Dark Realm", RIFT, FEIST_SAGAS)),
        "Raymond E Feist - [08 Darkwar Saga 02] - Into a Dark Realm (mobi)",
        A,
    ),
    (
        rec(
            "Not Till We Are Lost",
            ["Dennis E. Taylor"],
            sib("Not Till We Are Lost", BOBS, ["The Bobiverse"]),
        ),
        "Not Till We Are Lost (Bobiverse, Book 5) by Dennis E. Taylor 2025 [AZW3] [Retail]",
        A,
    ),
    (
        rec(
            "Not Till We Are Lost",
            ["Dennis E. Taylor"],
            sib("Not Till We Are Lost", BOBS, ["The Bobiverse"]),
        ),
        "Taylor, Dennis E - Bobiverse 05 - Not Till We Are Lost",
        A,
    ),
    (
        rec("Heaven's River", ["Dennis E. Taylor"], sib("Heaven's River", BOBS, ["The Bobiverse"])),
        "Heaven's River (Bobiverse, Book 4) by Dennis E. Taylor 2021 [AZW3] [Retail]",
        A,
    ),
    (
        rec("The Fifteens", ["David Achord"], ["Zombie Rules"]),
        "David Achord - [Zombie Rules 07] - The Fifteens (epub)",
        A,
    ),
    # test.29: refused on purpose by the author rule (co-author only, no ISBN)
    (
        rec("Murder in LaMut", ["Raymond E. Feist", "Joel Rosenberg"]),
        "Murder in LaMut (Legends of the Riftwar, Book 2) by Joel Rosenberg 2007 [EPUB] [Retail]",
        R,
    ),
    # test.29 accepted samples, right
    (JAMES, "Percival Everett - James (retail) (epub)", A),
    (
        rec("Jimmy and the Crawler", FEIST, sib("x", RIFT)),
        "Raymond E Feist - [05 Riftwar Legacy 04] - Jimmy and the Crawler (retail) (epub)",
        A,
    ),
    (
        rec("Jimmy and the Crawler", FEIST, sib("x", RIFT)),
        "Jimmy and the Crawler (The Riftwar Legacy, Book 4) by Raymond E. Feist 2013 [EPUB] [Retail]",
        A,
    ),  # noqa: E501
    (
        rec("The Correspondent", ["Virginia Evans"]),
        "Virginia.Evans-The.Correspondent.A.Novel.2025.RETAIL.EPUB",
        A,
    ),
    (
        rec("The Correspondent", ["Virginia Evans"]),
        "Evans, Virginia - The Correspondent- (retail) [2025]",
        A,
    ),
    (ASHES, "Raymond E Feist - [The Firemane Saga 01] - King of Ashes (epub)", A),
    (NIGHTHAWKS, "Raymond E Feist - Darkwar 01 - Flight of the Nighthawks", A),
    (NIGHTHAWKS, "Raymond-E-Feist Darkwar 1 - Flight of the Nighthawks", A),
    (
        rec("All These Worlds", ["Dennis E. Taylor"]),
        Candidate("All These Worlds", ["Dennis E. Taylor"]),
        A,
    ),
    (
        rec("Heaven's River", ["Dennis E. Taylor"]),
        "Dennis E Taylor - Heaven's River (audio transcribe) (epub)",
        A,
    ),
    (
        rec("The Invisible Man", ["H. G. Wells"]),
        "The Invisible Man (Bantam Classics) by H. G. Wells 2005 [EPUB] [Retail]",
        A,
    ),
    (
        feist("Wrath of a Mad God", [("Darkwar Saga", "3")]),
        "Feist, Raymond E. - Darkwar 03 Wrath of a Mad God",
        A,
    ),
    (
        feist("Wrath of a Mad God", [("Darkwar Saga", "3")]),
        "Raymond E Feist - [Darkwar 03] - Wrath of a Mad God (v1.0)",
        A,
    ),
    (CROWN, "Raymond E Feist - [Chaoswar Saga 02] - A Crown Imperilled (epub)", A),
    (
        feist("A Kingdom Besieged", [("Chaoswar Saga", "1")]),
        "Raymond E Feist - [10 Chaoswar Saga 01] - A Kingdom Besieged (US) (retail) (epub)",
        A,
    ),
    (
        rec("The Girl with the Dragon Tattoo", ["Stieg Larsson"]),
        "Stieg Larsson - [Millennium 01] - The Girl with the Dragon Tattoo (v5.0)",
        A,
    ),
    (
        feist("Exile's Return", [("Conclave of Shadows", "3")]),
        "Raymond-E-Feist Conclave Of Shadows 3 - Exiles Return",
        A,
    ),
    (
        feist("Shadow of a Dark Queen", [("Serpentwar Saga", "1")]),
        "Feist Raymond E -Shadow Of A Dark Queen",
        A,
    ),
    # test.29 rejected samples, right
    (
        rec("Paradise", ALANSON, sib("Paradise", EF)),
        "Lily Seabrooke - A Quick Stop in Paradise (epub)",
        R,
    ),
    (rec("Paradise", ALANSON, sib("Paradise", EF)), "Ian Frazier - Paradise Bronx (epub)", R),
    (rec("Magician", FEIST), "Galen Beckett - The Magicians and Mrs. Quent (mobi)", R),
    (rec("Magician", FEIST), "Trent Jamieson - All You Magicians (retail) (epub)", R),
    (
        rec("James", ["Percival Everett"]),
        "Patterson, James - Alex Cross 36 - The Family Cross (2026)",
        R,
    ),
    (
        rec("James", ["Percival Everett"]),
        "Julie.James.About.That.Night.2012.RETAiL.EPUB.eBook-NODE",
        R,
    ),
    (
        rec("Exile's Return", FEIST),
        "Alison Stuart - [Guardians of the Crown 03] - Exile's Return (retail) (epub)",
        R,
    ),
    (
        rec("All These Worlds", ["Dennis E. Taylor"]),
        "All These Condemned by John D. MacDonald 2014 [EPUB] [Retail]",
        R,
    ),
    # test.30 hand checks
    # test.31 hand checks
    (
        rec("The War of the Worlds", ["H. G. Wells"]),
        "H.G. Wells - The War of the Worlds (2018) (Insight Comics) (Digital-Empire)",
        R,
    ),
    (
        feist("The Darkwar Saga", is_collection=True),
        "Raymond E Feist - [Darkwar Saga 01-03] - The Complete Darkwar Trilogy Omnibus (US) (epub)",
        A,
    ),
    (
        rec("For We Are Many", ["Dennis E. Taylor"]),
        Candidate("Wir sind Götter", ["Dennis E. Taylor"], language="GER"),
        R,
    ),
    (
        rec("For We Are Many", ["Dennis E. Taylor"]),
        Candidate("For We Are Many", ["Dennis E. Taylor"], language="ENG"),
        A,
    ),
    (
        rec("Red Rabbit: Roman", ["Tom Clancy"], language="de"),
        Candidate("Red Rabbit", ["Tom Clancy"], language="en"),
        R,
    ),  # English edition: language rule
    (
        rec("Red Rabbit: Roman", ["Tom Clancy"], language="de"),
        Candidate("Red Rabbit", ["Tom Clancy"], language="de"),
        A,
    ),  # "Roman" = "novel": a label
    *[
        (
            rec(
                t,
                ["Raymond E. Feist", "Joel Rosenberg", "S. M. Stirling"],
                sib(t, ["Honoured Enemy", "Murder in LaMut", "Jimmy the Hand"]),
            ),
            "The Complete Legends of the Riftwar Trilogy (Legends of the Riftwar: Honoured Enemy, "
            "Book 1; Murder in Lamut, Book 2; Jimmy the Hand, Book 3) by Raymond E. Feist",
            R,
        )
        for t in ("Honoured Enemy", "Murder in LaMut", "Jimmy the Hand")
    ],
    (
        rec("The War of the Worlds", ["H. G. Wells"]),
        Candidate("The War of the Worlds", ["H.G. Wells"]),
        A,
    ),
    (
        rec("The War of the Worlds", ["H.G. Wells"]),
        Candidate("The War of the Worlds", ["HG Wells"]),
        A,
    ),
    (
        rec("The Island of Dr. Moreau", ["Wells, H. G."]),
        Candidate("The Island of Dr. Moreau", ["H G Wells"]),
        A,
    ),
    # rule 4 (reversed at T40): a matching series number never
    # excuses a title that runs on; without the full title in the record it is refused.
    (
        rec(
            "Krondor",
            FEIST,
            [t for t in RIFT if t != "Krondor: Tear of the Gods"],
            series=[("Riftwar Legacy", "2")],
        ),
        "Raymond E Feist - [Riftwar Legacy 02] - Krondor- Tear of the Gods (epub)",
        R,
    ),
    (
        feist("Krondor", [("Riftwar Legacy", "2")]),
        "Raymond E Feist - [Riftwar Legacy 01] - Krondor-The Betrayal (epub)",
        R,
    ),
    # series record after the title is a label when the catalog knows it as a series
    (
        rec(
            "Heaven's River",
            ["Dennis E. Taylor"],
            ["The Bobiverse", "For We Are Many"],
            known_series={"Bobiverse"},
        ),
        "Heaven's River (Bobiverse, Book 4) by Dennis E. Taylor 2021 [AZW3] [Retail]",
        A,
    ),
    # test.33 replay checks
    *[
        (
            rec(
                t,
                ["Raymond E. Feist", "Joel Rosenberg", "William R. Forstchen"],
                sib(t, ["Honoured Enemy", "Murder in LaMut", "Jimmy the Hand"]),
            ),
            "The Complete Legends of the Riftwar Trilogy (Legends of the Riftwar: Honoured Enemy, "
            "Book 1; Murder in Lamut, Book 2; Jimmy the Hand, Book 3) by Raymond E. Feist 2013",
            R,
        )
        for t in ("Murder in LaMut",)
    ],
    (
        rec(
            "Krondor",
            FEIST,
            [t for t in RIFT if t != "Krondor: Tear of the Gods"],
            alternate_titles=["Krondor: Tear of the Gods"],
        ),
        "Feist, Raymond E. - Riftwar Legacy 03 Krondor Tear Of The Gods",
        A,
    ),
    (
        rec("Magician", FEIST, sib("Magician", RIFT)),
        "Raymond E Feist - Magician Revised edition (UK)",
        A,
    ),
    (
        rec("The Island of Dr. Moreau", ["H. G. Wells"]),
        "H. G. Wells - The Island of Dr. Moreau Signet Classics edition",
        A,
    ),
    (
        rec("The Invisible Man", ["H. G. Wells"]),
        "H. G. Wells - The Invisible Man Duke Classics edition",
        A,
    ),
    (
        rec("The Invisible Man", ["H. G. Wells"]),
        "H. G. Wells - The Invisible Man SF Masterworks edition",
        A,
    ),
    (
        rec("Honoured Enemy", ["Raymond E. Feist", "William R. Forstchen"], sib("x", RIFT)),
        "Raymond E Feist - Honoured Enemy and William R Forstchen (epub)",
        A,
    ),
    (
        feist("Talon of the Silver Hawk", [("Conclave of Shadows", "1")]),
        "Raymond-E-Feist Conclave of Shadows Talon of the Silver Hawk",
        A,
    ),
    (
        rec(
            "Talon of the Silver Hawk",
            FEIST,
            sib("Talon of the Silver Hawk", RIFT),
            known_series={"Conclave of Shadows"},
        ),
        "Raymond-E-Feist Conclave of Shadows Talon of the Silver Hawk",
        A,
    ),
    # T35, as classes: a series name before the title without any series
    # data; works by others built on the book.
    (
        # T38 (reverses T36): no series data, but the words sit between
        # the author and the title, so they are a series label by the name's shape.
        rec("Talon of the Silver Hawk", FEIST),
        "Raymond-E-Feist Conclave of Shadows Talon of the Silver Hawk",
        A,
    ),
    (
        rec("Talon of the Silver Hawk", FEIST, known_series={"Conclave of Shadows"}),
        "Raymond-E-Feist Conclave of Shadows Talon of the Silver Hawk",
        A,
    ),
    (
        rec("The Time Machine", ["H. G. Wells"]),
        "Timelines: Stories Inspired by H.G. Wells' The Time Machine",
        R,
    ),
    (rec("The Time Machine", ["H. G. Wells"]), "The Time Machine Retold - H. G. Wells", R),
    (
        rec("The Time Machine", ["H. G. Wells"]),
        "H. G. Wells - The Time Machine (Penguin Classics) epub",
        A,
    ),
    (rec("James", ["Percival Everett"]), "Percival Everett - James (2024) [m4b]", A),
    (rec("Magician", FEIST, ["The Last Magician"]), "Raymond E Feist - The Last Magician", R),
    (rec("Dark Age", ["Pierce Brown"]), "Pierce Brown - Dark Age (Dramatized Adaptation) [m4b]", A),
    (rec("Dune", ["Frank Herbert"]), "Dune: The Graphic Novel Adaptation - Frank Herbert", R),
    # A one-word main title names the book unless the catalog has a book with that title.
    (
        rec("Atmosphere: A Love Story", ["Taylor Jenkins Reid"]),
        "Taylor Jenkins Reid - Atmosphere [M4B]",
        A,
    ),
    (rec("Krondor: The Betrayal", FEIST, ["Krondor"]), "Raymond E. Feist - Krondor (epub)", R),
    (
        rec("Atmosphere: Volume Two", ["Taylor Jenkins Reid"]),
        "Taylor Jenkins Reid - Atmosphere [M4B]",
        R,
    ),
    (
        rec("Enshittification", ["Cory Doctorow"]),
        "Cory Doctorow - Enshittification.2025.RETAIL.par2",
        R,
    ),
    (rec("Enshittification", ["Cory Doctorow"]), "Doctorow Cory - Enshittification (2025)", A),
    # T36: words running into the title from before, in its own segment.
    (rec("Magician", FEIST), "Raymond E Feist - The Last Magician", R),
    (KRONDOR, "Der Dieb von Krondor", R),
    (KRONDOR, "Krondor Saga 01 - Die Verschwoerung der Magier", R),
    (KRONDOR, "Krondor Saga 02 - Im Labyrinth der Schatten", R),
    (MID, "Die Erben von Midkemia 1 - Silberdorn", R),
    (MID, "Die Legenden von Midkemia 3 - Die Schwarzen Roben", R),
    (MID, "Midkemia Saga 1", R),
    (feist("Magician", [("The Riftwar Saga", "1")]), "Raymond E Feist Riftwar Saga 01 Magician", A),
    (CROWN, "Ein Kronprinz in Gefahr - A Crown Imperilled German", R),
    (
        rec("The Girl with the Dragon Tattoo", ["Stieg Larsson"]),
        "Larsson Stieg-Girl With The Dragon Tattoo The",
        A,
    ),
    (
        rec(
            "The Serpentwar Saga",
            FEIST,
            ["Shadow of a Dark Queen", "The Serpentwar Saga 4-Book Bundle"],
            is_collection=True,
        ),
        Candidate("The Serpentwar Saga 4-book Bundle", ["Raymond E. Feist"]),
        R,
    ),  # T41: the catalog's separate bundle record
    (
        rec("The Serpentwar Saga", FEIST, ["Shadow of a Dark Queen"], is_collection=True),
        "Raymond E. Feist - The Serpentwar Saga Omnibus",
        A,
    ),
    (
        rec("The Serpentwar Saga", FEIST, ["Shadow of a Dark Queen"], is_collection=True),
        "Raymond E. Feist - The Serpentwar Saga Complete Box Set",
        A,
    ),
]
CASES += HAND_CHECKED

# T37: the replay runs each fix-list name against this catalog's
# own record, so a (book, name) pair appears once, with the verdict the decided rules give.
# Variants that depend on facts only the fixture supplies (no series data, an ISBN, a
# structured language, another credit form) run in the unit tests only.
DECIDED = {
    ("midkemia", "Midkemia - Stephen Abrams"): R,  # a co-author alone, no ISBN (T25-1)
    # The catalog's edition title "Midkemia: The Chronicles of Pug" makes the subtitle known.
    (
        "midkemia",
        "Raymond E Feist - [Riftwar] - Midkemia- The Chronicles of Pug - Stephen "
        "Abrams (v5.0) (epub)",
    ): A,
    ("red rabbit: roman", "Red Rabbit"): A,  # the German record's own edition
    # The catalog's series name is a known label.
    ("talon of the silver hawk", "Raymond-E-Feist Conclave of Shadows Talon of the Silver Hawk"): A,
}
CONTEXT_CASES = []


def _split(cases):
    keep, seen = [], set()
    for book, cand, expected in cases:
        text = cand.text if isinstance(cand, Candidate) else cand
        key = (book.title.lower(), text)
        decided = DECIDED.get(key, expected)
        if key in seen or decided is not expected:
            CONTEXT_CASES.append((book, cand, expected))
        else:
            seen.add(key)
            keep.append((book, cand, expected))
    return keep


CASES = _split(CASES)

# Every decided rule has a named check (added after test.35: a rule that drops out must
# show as FAILED). Each case: (book, name, accept?, part of the reason or None). The replay's
# fix-list section runs these through the app path.
MAGICIAN = feist("Magician", [("The Riftwar Saga", "1")])
DUNE = rec("Dune", ["Frank Herbert"], ["Dune Messiah"])
SERPENTWAR = rec("The Serpentwar Saga", FEIST, ["Shadow of a Dark Queen"], is_collection=True)
DRAGON = rec(
    "The Girl with the Dragon Tattoo", ["Stieg Larsson"], ["The Girl Who Played with Fire"]
)
EF_BOOK = rec(
    "Columbus Day", ["Craig Alanson"], [t for t in EF if t != "Columbus Day"],
    series=[("Expeditionary Force", "1")],
)  # fmt: skip
FE = ["Raymond E. Feist"]
INVENTED = {
    "Mara Quill",
    "Osric Venn",
    "Odile French",
    "Ines Varga-Lindqvist",
    "Piet van der Molen",
    "P. J. Varga",
}  # authors of invented fixture books (never in a real catalog)
U = "unconfirmed"  # accepted as this book, but the stated series number is not confirmed
WARDENS = ["Glass Harbour", "Ember Road", "The Salt King", "Moth Lantern"]
QUILL = rec("Ember Road", ["Mara Quill"], [t for t in WARDENS if t != "Ember Road"])
QUILL_PLACES = rec(
    "Ember Road", ["Mara Quill"], [t for t in WARDENS if t != "Ember Road"],
    series_positions={"The Lantern Wardens": {"1": "Glass Harbour", "3": "The Salt King"}},
)  # fmt: skip
QUILL_ALT = rec(
    "Ember Road", ["Mara Quill"], [t for t in WARDENS if t != "Ember Road"],
    alternate_titles=["The Lantern Wardens"], known_series={"The Lantern Wardens"},
)  # fmt: skip
QUILL_SAVED = rec(
    "Ember Road", ["Mara Quill"], [t for t in WARDENS if t != "Ember Road"],
    series=[("The Lantern Wardens", "2")],
)  # fmt: skip
OSRIC = rec("The Quiet Shore", ["Osric Venn"], [])  # T39: an invented standalone
# T39 (measure classes): invented authors whose names carry a language word, a hyphenated
# surname or a particle, and an invented title with an ampersand.
ODILE = rec("Salt Lantern", ["Odile French"], [])
INES = rec("The Copper Bell", ["Ines Varga-Lindqvist"], [])
PIET = rec("Low Water", ["Piet van der Molen"], [])
HARROW = rec("Harrow & the Nightjar", ["Mara Quill"], [])
# T40: invented "Krondor class": a short catalog title whose full
# title (an edition's) has a subtitle; the book sits in a sub-series and a wider cycle.
TIDE = rec(
    "Harbour", ["Mara Quill"], ["Harbour: The Grey Gate", "Harbour: The Iron Pilot"],
    alternate_titles=["Harbour: The Salt Tide"],
    series=[("Tide Wardens", "3"), ("Quill Cycle", "15")],
)  # fmt: skip
# T40 (live measure class): a series named after its first book, written before the title.
GLASS = rec("Ember Road", ["Mara Quill"], ["Glass Harbour", "Moth Lantern"],
            series=[("Glass Harbour", "3")])  # fmt: skip
# T40 (live measure classes), invented: a title that carries its series number; a sibling
# title inside the series name; an author written with run-together initials.
TIDES15 = rec("Salt Tides 15", ["Osric Venn"], ["Salt Tides 14", "Salt Tides 16"],
              series=[("Salt Tides", "15")])  # fmt: skip
WREN = rec("The Quiet Shore", ["Osric Venn"], ["Wren", "Wren Rising"],
           series=[("Wren Archive", "2")])  # fmt: skip
INITIALS = rec("Copper Moth", ["P. J. Varga"], [])
RULES = {
    "numbers in the title, sibling titles in series names, run-together initials": [
        (TIDES15, "Osric Venn - Salt Tides Book 16 - Salt Tides 15", R, "series number 16"),
        (TIDES15, "Osric Venn - Salt Tides Book 15 - Salt Tides 15", A, None),
        (TIDES15, "Osric Venn - Salt Tides 15 (epub)", A, None),
        (TIDES15, "Osric Venn - Salt Tides 16", R, None),
        (WREN, "Osric Venn - Wren Archive 2 - The Quiet Shore", A, None),
        (WREN, "Osric Venn - [Wren Archive 02] - The Quiet Shore (epub)", A, None),
        (WREN, "Osric Venn - Wren - The Quiet Shore", R, "another book"),
        (WREN, "Osric Venn - The Quiet Shore & Wren", R, None),
        (INITIALS, "Copper.Moth.PJ.Varga.Unabridged.Audiobook.MP3-GRP", A, None),
        (INITIALS, "Copper.Moth.Rising.PJ.Varga.MP3-GRP", R, None),
    ],
    "a series named after its first book, then the title (a list is a collection)": [
        (GLASS, "Mara Quill - Glass Harbour - Ember Road", A, None),
        (GLASS, "Mara-Quill Glass Harbour Ember Road", A, None),
        (GLASS, "Mara Quill - Glass Harbour, Ember Road", R, None),
        (GLASS, "Mara Quill - Glass Harbour & Ember Road", R, None),
        (GLASS, "Mara Quill - Moth Lantern Ember Road", R, None),
    ],
    "a lookup's series number never overrides the title; numbers compare per series": [
        (TIDE, "Mara Quill - [Tide Wardens 01] - Harbour-The Grey Gate (epub)", R, None),
        (TIDE, "[05 Tide Wardens 01] - Harbour-The Grey Gate (mobi)", R, None),
        (TIDE, "Mara Quill - [Tide Wardens 03] - Harbour- The Grey Gate", R, "continues"),
        (TIDE, "Mara Quill Tide Wardens 03 Harbour The Salt Tide", A, None),
        (TIDE, "Mara Quill - [Tide Wardens 03] - Harbour- The Salt Tide (epub)", A, None),
        (TIDE, "Mara Quill - Quill Cycle 15 - Harbour- The Salt Tide", A, None),
        (TIDE, "Mara Quill - Quill Cycle 15 - Tide Wardens 03 - Harbour The Salt Tide", A, None),
        (TIDE, "Mara Quill - Quill Cycle 03 - Harbour The Salt Tide", R, "series number"),
        (TIDE, "Mara Quill - Tide Wardens 15 - Harbour The Salt Tide", R, "series number"),
    ],
    "12-09 name and title variations (incl. inverted articles)": [
        (DRAGON, "Larsson Stieg-Girl With The Dragon Tattoo The", A, None),
        (DRAGON, "Stieg Larsson - Girl with the Dragon Tattoo, The", A, None),
        (MAGICIAN, "Feist, Raymond E. - Magician", A, None),
        (MAGICIAN, "R.E. Feist - Magician", A, None),
        (MAGICIAN, "RE Feist - Magician", A, None),
        (MAGICIAN, "Raymond E Feist - Magicián", A, None),
        (MAGICIAN, "Raymond Feist - Magician (2014)", A, None),
        (EF_BOOK, "Craig Alanson - Expeditionary Force 01 - Columbus Day", A, None),
    ],
    "foreign editions are not evidence": [
        (
            CROWN,
            Candidate("Ein Kronprinz in Gefahr - A Crown Imperilled German", FE),
            R,
            "language",
        ),
        (CROWN, Candidate("A Crown Imperilled (German Edition)", FE), R, "language"),
    ],
    "a series number contradicting the saved position refuses": [
        (FOXES, Candidate("Conclave Of Shadows - 1 - King of Foxes", FE), R, "series number"),
        (FOXES, "Raymond E Feist - Conclave Of Shadows - 1 - King of Foxes", R, "series number"),
        # No saved position, but the catalog knows book 1 of the series is another book.
        (
            feist(
                "King of Foxes",
                series_positions={"Conclave of Shadows": {"1": "Talon of the Silver Hawk"}},
            ),
            "Raymond E Feist - Conclave Of Shadows - 1 - King of Foxes",
            R,
            "series number",
        ),
        (FOXES, Candidate("Conclave Of Shadows - 2 - King of Foxes", FE), A, None),
        # T39: no source knows the position: accepted, downloaded, noted.
        (
            feist("King of Foxes"),
            "Raymond E Feist - Conclave Of Shadows - 1 - King of Foxes",
            U,
            "book 1",
        ),
    ],
    # Collection releases are never downloaded; a collection request
    # becomes one request per book. The replay also checks the app's download rule.
    "collections: a collection release is never this book": [
        (MAGICIAN, "Raymond E. Feist - The Riftwar Saga Box Set", R, None),
        (MAGICIAN, "Raymond E. Feist - Riftwar Saga Books 1-3", R, None),
        (MAGICIAN, "Raymond E. Feist - Magician Omnibus", R, None),
    ],
    "another work (summary, sample, adaptation)": [
        (DUNE, "Frank Herbert - Dune (Summary)", R, "another work"),
        (DUNE, "Dune: The Graphic Novel Adaptation - Frank Herbert", R, None),
        (DUNE, "Frank Herbert - Dune - Sample", R, None),
    ],
    "study guides only when requested": [
        (DUNE, "Frank Herbert - Dune Study Guide", R, None),
    ],
    "a title continuing into an unknown subtitle refuses": [
        (DUNE, "Frank Herbert - Dune Unknown Shores", R, "continues"),
        (MAGICIAN, "Raymond E Feist - Magician (Riftwar Saga 1)", A, None),
    ],
    "known labels before the title are removed; leftover words running into it refuse": [
        (
            rec("Talon of the Silver Hawk", FEIST, known_series={"Conclave of Shadows"}),
            "Raymond-E-Feist Conclave of Shadows Talon of the Silver Hawk",
            A,
            None,
        ),
        (MAGICIAN, "Raymond E Feist - Unabridged Retail 2014 Magician", A, None),
        (MAGICIAN, "Raymond E Feist - The Last Magician", R, None),
        (KRONDOR, Candidate("Der Dieb von Krondor", FE), R, "longer"),
        (MAGICIAN, "Raymond E Feist - Magician", A, None),
        (MAGICIAN, "Raymond E Feist Riftwar Saga 01 Magician", A, None),
    ],
    # T38: the class "catalog has no series data", with invented
    # titles. The catalog knows the author's other books but no series name or position.
    "catalog has no series data: labels by shape, unknown numbers accept with a logged note": [
        (QUILL, "Mara-Quill Lantern Wardens Ember Road", A, None),
        (QUILL, "Mara Quill Lantern Wardens Ember Road (epub)", A, None),
        (QUILL, "Mara Quill - Ember Road (epub)", A, None),
        (QUILL, "Mara Quill - The Lantern Wardens - 1 - Ember Road", U, "book 1"),
        (QUILL, "Mara Quill - [Lantern Wardens 02] - Ember Road (epub)", U, "book 2"),
        (QUILL, "Ember Road (Lantern Wardens, Book 2) by Mara Quill [EPUB]", U, "book 2"),
        (QUILL, "Mara Quill - The Last Ember Road", R, "longer"),
        (QUILL, "Mara Quill - The Lantern Wardens 3-book Bundle", R, None),
        # The catalog knows another book's place (from that book's record): refused.
        (QUILL_PLACES, "Mara Quill - The Lantern Wardens - 1 - Ember Road", R, "series number"),
        (QUILL_PLACES, "Mara Quill - The Lantern Wardens - 2 - Ember Road", U, "book 2"),
        # The series name stored as an alternate title (King of Foxes class) is a label,
        # never this book's title.
        (QUILL_ALT, "Mara Quill - The Lantern Wardens (epub)", R, None),
        (QUILL_ALT, "Mara Quill - The Lantern Wardens - Ember Road (epub)", A, None),
        # A known position settles the number either way.
        (QUILL_SAVED, "Mara Quill - The Lantern Wardens - 2 - Ember Road", A, None),
        (QUILL_SAVED, "Mara Quill - The Lantern Wardens - 1 - Ember Road", R, "series number"),
    ],
    # T39: the series number is the number attached to the series
    # name; reading-order and list prefixes are not series numbers. Invented titles.
    "reading-order and list prefixes are not series numbers": [
        (QUILL_SAVED, "Mara Quill [07 Lantern Wardens 02] Ember Road", A, None),
        (QUILL_SAVED, "20. Lantern Wardens 02 - Ember Road - Mara Quill", A, None),
        (QUILL_SAVED, "Mara Quill - 07 - Lantern Wardens 02 - Ember Road", A, None),
        (QUILL_SAVED, "Mara Quill - Book 2 of Lantern Wardens - Ember Road", A, None),
        (QUILL_SAVED, "Mara Quill [07 Lantern Wardens 03] Ember Road", R, "series number 3"),
        (QUILL_SAVED, "Mara Quill - Book 3 of Lantern Wardens - Ember Road", R, "series number"),
        (OSRIC, "008 The Quiet Shore - Osric Venn", A, None),
        (OSRIC, "Osric Venn - 12. The Quiet Shore (epub)", A, None),
        (OSRIC, "[031 Osric Venn - The Quiet Shore]", A, None),
    ],
    "author names and title punctuation (measure classes)": [
        (ODILE, "Odile French - Salt Lantern (epub)", A, None),
        (ODILE, "French, Odile - Salt Lantern", A, None),
        (ODILE, "Odile French - Salt Lantern (French Edition)", R, "language"),
        (INES, "Varga-Lindqvist, Ines - The Copper Bell", A, None),
        (INES, "Ines Varga-Lindqvist - The Copper Bell", A, None),
        (PIET, "van der Molen, Piet - Low Water (epub)", A, None),
        (HARROW, "Mara Quill - Harrow and the Nightjar", A, None),
        (HARROW, "Mara Quill - Harrow the Nightjar", A, None),
        (HARROW, "Mara Quill - Harrow", R, None),
    ],
    "the title used as a series name refuses": [
        (MID, "Midkemia Saga 1", R, None),
        (KRONDOR, Candidate("Krondor Saga 02 - Im Labyrinth der Schatten", FE), R, None),
    ],
}


def agrees(v, expected, why=None) -> bool:
    """A rule case's expectation: accept (clean), reject, or U (accepted and downloaded as
    this book, with a logged note that the stated series number is unconfirmed; T39: an
    unknown position never blocks)."""
    unconfirmed = getattr(v, "unconfirmed", None)
    if expected == U:
        return bool(v.accepted and unconfirmed and (not why or why in unconfirmed))
    if expected is True and unconfirmed:
        return False
    return v.accepted is expected and (not why or why in (v.reason or ""))


def rule_results(verdict=None):
    """[(rule, ok, [failures])]; ``verdict(book, cand)`` defaults to the matcher in app mode
    (structured language left to the profile)."""
    verdict = verdict or (lambda book, cand: match(cand, book, languages=False))
    out = []
    for name, cases in RULES.items():
        bad = []
        for book, cand, expected, why in cases:
            cand = cand if isinstance(cand, Candidate) else Candidate(cand)
            v = verdict(book, cand)
            if not agrees(v, expected, why):
                bad.append((book.title, cand.text, expected, v.reason, v.unconfirmed))
        out.append((name, not bad, bad))
    return out


def contradictions():
    """Fix-list and rule cases that say opposite things about the same name for the same
    catalog book (the replay runs both against one catalog record)."""
    seen, bad = {}, []
    for book, cand, expected in CASES + [c[:3] for cs in RULES.values() for c in cs]:
        cand = cand if isinstance(cand, Candidate) else Candidate(cand)
        if set(book.authors) & INVENTED:
            continue  # invented books never meet a catalog record: each fixture stands alone
        # T39: the same name may get opposite answers for different series facts (a known
        # position refuses a contradicting number; no known position accepts with a note).
        facts = (tuple(book.series), tuple(sorted(book.series_positions)))
        key = (book.title.lower(), cand.text, tuple(cand.identifiers), cand.language, facts)
        if seen.setdefault(key, expected) is not expected:
            bad.append((book.title, cand.text))
    return bad


def run():
    wrong = [("contradiction", *row) for row in contradictions()]
    for book, cand, expected in CASES + CONTEXT_CASES:
        cand = cand if isinstance(cand, Candidate) else Candidate(cand)
        v = match(cand, book)
        if v.accepted is not expected:
            wrong.append((book.title, cand.text, expected, v.reason))
    # App mode: the structured language is the profile's; everything else must agree.
    for book, cand, expected in CASES + CONTEXT_CASES:
        cand = cand if isinstance(cand, Candidate) else Candidate(cand)
        if cand.language is None and match(cand, book, languages=False).accepted is not expected:
            wrong.append(("app mode", book.title, cand.text, expected))
    total = len(CASES) + len(CONTEXT_CASES)
    print(
        f"{total - len(wrong)} of {total} as labelled ({len(CASES)} fix-list, "
        f"{len(CONTEXT_CASES)} fixture-context only)"
    )
    for row in wrong:
        print("  DIFF", row)
    for name, ok, bad in rule_results():
        print(f"RULE {name}: {'ok' if ok else 'FAILED'}")
        for row in bad:
            print("  ", row)


if __name__ == "__main__":
    run()

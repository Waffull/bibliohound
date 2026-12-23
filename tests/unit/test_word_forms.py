"""Every written form of the same words (0.9.3 variant rule), tested across many books."""

import pytest

from app.domain.person_names import authors_agree, same_person
from app.domain.title_matching import (
    compatible_title,
    exact_title_key,
    request_title_agrees,
    title_search_variants,
)
from app.domain.word_forms import same_words, words

SAME_TITLE = [
    # Abbreviations, any case, punctuation and spacing.
    ("The Island of Dr. Moreau", "The Island of Doctor Moreau"),
    ("THE ISLAND OF DR MOREAU", "the island of doctor moreau"),
    ("Doctor Sleep", "Dr. Sleep"),
    ("Dr Jekyll and Mr Hyde", "Doctor Jekyll and Mister Hyde"),
    (
        "The Strange Case of Dr. Jekyll & Mr. Hyde",
        "The Strange Case of Doctor Jekyll and Mister Hyde",
    ),
    ("Mrs. Dalloway", "Mrs Dalloway"),
    ("Mr. Mercedes", "Mister Mercedes"),
    ("St. Petersburg", "Saint Petersburg"),
    ("Miracle on 34th St.", "Miracle on 34th Street"),
    ("Mt. Analogue", "Mount Analogue"),
    ("Capt. Blood", "Captain Blood"),
    ("Lt. Hornblower", "Lieutenant Hornblower"),
    ("Sgt. Pepper", "Sergeant Pepper"),
    ("Kramer vs. Kramer", "Kramer versus Kramer"),
    ("A Xmas Carol", "A Christmas Carol"),
    ("Rock 'n' Roll", "Rock and Roll"),
    ("Pride & Prejudice", "Pride and Prejudice"),
    ("Angels ＆ Demons", "Angels and Demons"),
    ("The No. 1 Ladies' Detective Agency", "The Number 1 Ladies Detective Agency"),
    ("The #1 Ladies' Detective Agency", "The No. 1 Ladies' Detective Agency"),
    # Numbers as digits or words.
    ("Twenty Thousand Leagues Under the Sea", "20,000 Leagues Under the Sea"),
    ("20000 Leagues Under the Sea", "Twenty Thousand Leagues Under the Sea"),
    ("One Hundred Years of Solitude", "100 Years of Solitude"),
    ("One Hundred and One Dalmatians", "101 Dalmatians"),
    ("Nineteen Eighty-Four", "1984"),
    ("2001: A Space Odyssey", "Two Thousand and One: A Space Odyssey"),
    ("Slaughterhouse-Five", "Slaughterhouse 5"),
    ("Catch-22", "Catch Twenty-Two"),
    ("Fahrenheit 451", "Fahrenheit Four Hundred Fifty-One"),
    ("The Three Musketeers", "The 3 Musketeers"),
    ("Around the World in Eighty Days", "Around the World in 80 Days"),
    ("Fifty Shades of Grey", "50 Shades of Gray"),
    ("The Fifth Season", "The 5th Season"),
    ("The Twenty-First Birthday", "The 21st Birthday"),
    ("A Hundred Years of Lies", "100 Years of Lies"),
    ("Ocean's Eleven", "Oceans 11"),
    # Roman numerals: letter or number.
    ("The Godfather Part II", "The Godfather Part 2"),
    ("The Godfather Part II", "The Godfather Part Two"),
    ("Henry VIII", "Henry 8"),
    ("Star Wars Episode IV", "Star Wars Episode 4"),
    ("Malcolm X", "Malcolm X"),
    ("The King and I", "The King and I"),
    ("Planet X", "Planet X"),
    # Initials and spacing.
    ("The A.B.C. Murders", "The ABC Murders"),
    ("The A B C Murders", "The ABC Murders"),
    ("Spider-Man: Homecoming", "Spiderman: Homecoming"),
    ("Ender's Game", "Enders Game"),
    ("Charlie and the Chocolate Factory", "Charlie & the Chocolate-Factory"),
    # UK/US spellings.
    ("The Colour of Magic", "The Color of Magic"),
    ("The Colour Purple", "The Color Purple"),
    ("Flowers for Algernon: A Labour of Love", "Flowers for Algernon: A Labor of Love"),
    ("The Honourable Schoolboy", "The Honorable Schoolboy"),
    ("Armour of Light", "Armor of Light"),
    ("Theatre of the Mind", "Theater of the Mind"),
    ("Journey to the Centre of the Earth", "Journey to the Center of the Earth"),
    ("The Spectre", "The Specter"),
    ("The Organisation", "The Organization"),
    ("Realising Dreams", "Realizing Dreams"),
    ("Analysing the Past", "Analyzing the Past"),
    ("Paralysed", "Paralyzed"),
    ("The Catalogue of Ships", "The Catalog of Ships"),
    ("Dialogues", "Dialogs"),
    ("Travelling Light", "Traveling Light"),
    ("The Traveller", "The Traveler"),
    ("Marvellous Machines", "Marvelous Machines"),
    ("The Grey King", "The Gray King"),
    ("Defence of the Realm", "Defense of the Realm"),
    ("Licence to Kill", "License to Kill"),
    ("The Plough and the Stars", "The Plow and the Stars"),
    ("Judgement Day", "Judgment Day"),
    ("Mediaeval Lives", "Medieval Lives"),
    ("The Encyclopaedia of Myths", "The Encyclopedia of Myths"),
    # Leading and inverted articles.
    ("Time Machine, The", "The Time Machine"),
    ("Time Machine", "The Time Machine"),
    ("Hobbit, The", "Hobbit"),
    ("Wrinkle in Time, A", "A Wrinkle in Time"),
    ("Unfortunate Event, An", "An Unfortunate Event"),
    ("War of the Worlds, The", "War of the Worlds"),
    # Accents and letters Unicode does not decompose.
    ("Les Misérables", "Les Miserables"),
    ("Łódź Stories", "Lodz Stories"),
    ("Ærø", "Aero"),
]

DIFFERENT_TITLE = [
    ("The Time Machine", "The Machine Time"),  # word order still matters
    ("Four Past Midnight", "For Past Midnight"),  # short words keep their spelling
    ("Your Story", "Yor Story"),
    ("The Godfather Part II", "The Godfather Part 3"),
    ("Catch-22", "Catch-23"),
    ("Nineteen Eighty-Four", "1985"),
    ("Henry VIII", "Henry VII"),
    ("Malcolm X", "Malcolm Y"),
    ("AT&T", "AT and T"),
    ("Angels Demons", "Angels & Demons"),
    ("The Island of Dr. Moreau", "The Island of Dr. Moreau Returns"),
    ("Sense and Sensibility", "Pride and Prejudice"),
    ("The Hobbit", "The Hobbits"),
]


@pytest.mark.parametrize(("left", "right"), SAME_TITLE)
def test_every_written_form_of_a_title_is_the_same_title(left, right):
    assert same_words(left, right)
    assert same_words(right, left)
    assert compatible_title(left, right)
    assert compatible_title(right, left)


@pytest.mark.parametrize(("left", "right"), DIFFERENT_TITLE)
def test_different_words_or_order_stay_different(left, right):
    assert not same_words(left, right)
    assert not compatible_title(left, right)


def test_letters_stay_letters_and_numbers_become_digits():
    assert words("Malcolm X") == ["malcolm", "x"]
    assert words("The King and I") == ["the", "king", "and", "i"]
    assert words("Nineteen Eighty-Four") == ["1984"]
    assert words("Twenty Thousand Leagues") == ["20000", "leagues"]
    assert words("The Twenty-First Century") == ["the", "21th", "century"]
    assert words("Part 02") == ["part", "2"]


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("The Island of Dr. Moreau", "Island of Doctor Moreau"),
        ("Time Machine, The", "the time machine"),
        ("The Colour of Magic", "Color of Magic"),
        ("Twenty Thousand Leagues", "20,000 Leagues"),
    ],
)
def test_evidence_keys_agree_for_written_forms(left, right):
    assert exact_title_key(left) == exact_title_key(right)


def test_catalog_search_tries_abbreviated_and_inverted_spellings():
    assert "the island of doctor moreau" in title_search_variants("The Island of Dr. Moreau")
    assert "the time machine" in title_search_variants("Time Machine, The")
    assert len(title_search_variants("St. Mt. Dr. Mr. Mrs. No. Vol. Pt. Ch. Co.")) <= 32


@pytest.mark.parametrize(
    ("value", "work", "expected"),
    [
        ("The Island of Dr. Moreau (Signet Classics)", "The Island of Doctor Moreau", True),
        ("Time Machine, The (Penguin Classics)", "The Time Machine", True),
        ("The Odyssey (Translated by Emily Wilson)", "The Odyssey", False),
        ("Dune (Graphic Novel Edition)", "Dune", False),
        ("The Hobbit (Abridged Edition)", "The Hobbit", False),
        ("The Count of Monte Cristo (Omnibus Edition)", "The Count of Monte Cristo", False),
    ],
)
def test_edition_labels_still_guard_content(value, work, expected):
    assert request_title_agrees(value, work) is expected


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("H.G. Wells", "H. G. Wells"),
        ("H G Wells", "H. G. Wells"),
        ("HG Wells", "H. G. Wells"),
        ("Wells, H. G.", "H.G. Wells"),
        ("J.R.R. Tolkien", "J. R. R. Tolkien"),
        ("Antoine de St. Exupéry", "Antoine de Saint-Exupéry"),
        ("Gabriel García Márquez", "Gabriel Garcia Marquez"),
        ("Ursula K. Le Guin", "Ursula K. LeGuin"),
    ],
)
def test_author_spellings_name_the_same_person(left, right):
    assert same_person(left, right)


def test_extra_credited_people_need_permission():
    assert authors_agree(["H. G. Wells"], ["H. G. Wells", "Alfred Mac Adam"], allow_extra=True)
    assert not authors_agree(["H. G. Wells"], ["H. G. Wells", "Alfred Mac Adam"])
    assert not authors_agree(["H. G. Wells"], ["Alfred Mac Adam"], allow_extra=True)

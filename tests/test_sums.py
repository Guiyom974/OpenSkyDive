"""Sums, units, dates and the time elsewhere are answered on the spot, and nothing else is taken for one of them."""

from __future__ import annotations

import datetime as dt

import pytest

from openskydive import numerals, sums

# A Tuesday, 07:40 in the morning.
NOW = dt.datetime(2026, 12, 29, 7, 40, tzinfo=dt.timezone(dt.timedelta(hours=1)))


def answer(text: str) -> str:
    """Return what is said, or nothing when it is about something else."""
    found = sums.answer(text, NOW)
    return found.text if found else ""


@pytest.mark.parametrize(
    ("words", "digits"),
    [
        ("set it to thirty five", "set it to 35"),
        ("one hundred and twenty five", "125"),
        ("two thousand three hundred", "2300"),
        ("three point five", "3.5"),
        ("twenty-one", "21"),
        ("quatre-vingt-dix-sept", "97"),
        ("deux cent cinquante", "250"),
        ("mille deux cents", "1200"),
        ("vingt et un", "21"),
        ("soixante-quinze pour cent", "75 pour cent"),
        ("trois virgule cinq", "3.5"),
        ("bread and butter", "bread and butter"),
        ("five and seven", "5 and 7"),
        ("dix-huit et deux", "18 et 2"),
        ("the one on the left", "the one on the left"),
        ("pour cent", "pour cent"),
    ],
)
def test_number_words_become_digits(words: str, digits: str) -> None:
    assert numerals.in_digits(words) == digits


@pytest.mark.parametrize(
    ("asked", "said"),
    [
        ("What's 48 times 17?", "That is 816."),
        ("What is forty eight times seventeen", "That is 816."),
        ("Combien font 48 fois 17 ?", "Ça fait 816."),
        ("Add up 12, 45 and 78", "That is 135."),
        ("Additionne 12, 45 et 78", "Ça fait 135."),
        ("What's 18 percent of 225?", "That is 40.5."),
        ("C'est combien 18 pour cent de 225 ?", "Ça fait 40,5."),
        ("What's 80 euros with 20 percent off?", "That is 64 euros."),
        ("80 euros moins 20 pour cent, ça fait combien ?", "Ça fait 64 euros."),
        ("What's 250 euros plus 20 percent VAT?", "That is 300 euros."),
        ("250 euros hors taxe, ça fait combien TTC à 20 % ?", "Ça fait 300 euros."),
        ("Split 86 between 4 people", "That is 21.5 each."),
        ("Split 86 dollars between 4 people", "That is 21.50 dollars each."),
        ("Divise 86 par 4 personnes", "Ça fait 21,5 par personne."),
        ("1,250 divided by 5", "That is 250."),
        ("what's 2 to the power of 10", "That is 1,024."),
        ("square root of 144", "That is 12."),
        ("racine carrée de 144", "Ça fait 12."),
        ("12 squared", "That is 144."),
        ("what is (3 + 4) * 5", "That is 35."),
        ("7 divided by 0", "Nothing can be divided by zero."),
        ("10 / 3", "That is about 3.3333."),
        ("half of 90", "That is 45."),
        ("la moitié de 90", "Ça fait 45."),
        ("What percentage is 20 of 80?", "That is 25 percent."),
        ("20 is what percent of 80", "That is 25 percent."),
        ("What's a 15 percent tip on 60 dollars", "That is 9 dollars."),
        ("average of 4, 6 and 11", "That is 7."),
        ("calculate 0.1 plus 0.2", "That is 0.3."),
        ("Combien font 3,5 plus 1,5", "Ça fait 5."),
        ("how much is 1200 minus 350", "That is 850."),
        ("12x12", "That is 144."),
        ("2+2", "That is 4."),
        ("c'est quoi 20 pour cent de 150", "Ça fait 30."),
        ("divise 120 par 5", "Ça fait 24."),
    ],
)
def test_sums(asked: str, said: str) -> None:
    assert answer(asked) == said


@pytest.mark.parametrize(
    ("asked", "said"),
    [
        ("How many kilometres is 10 miles?", "10 miles is 16.09 kilometres."),
        ("10 miles, ça fait combien de kilomètres ?", "10 miles, ça fait 16,09 kilomètres."),
        ("Convert 5 foot 9 to centimetres", "5 feet 9 inches is 175.3 centimetres."),
        ("Convertis 3 litres en décilitres", "3 litres, ça fait 30 décilitres."),
        ("What's 350 Fahrenheit in Celsius?", "350 degrees Fahrenheit is 176.7 degrees Celsius."),
        ("How hot is 30 degrees in Fahrenheit?", "30 degrees Celsius is 86 degrees Fahrenheit."),
        ("350 Fahrenheit, ça fait combien en Celsius ?", "350 degrés Fahrenheit, ça fait 176,7 degrés Celsius."),
        ("30 degrés en Fahrenheit ?", "30 degrés Celsius, ça fait 86 degrés Fahrenheit."),
        ("how many ounces in 500 grams", "500 grams is 17.64 ounces."),
        ("how many minutes in 3 hours", "3 hours is 180 minutes."),
        ("how many seconds are in a day", "1 day is 86,400 seconds."),
        ("combien de grammes dans 2 livres", "2 livres, ça fait 907,2 grammes."),
        ("convert 100 kilometers per hour to miles per hour", "100 kilometres per hour is 62.14 miles per hour."),
        ("2 cups in millilitres", "2 cups is 473.2 millilitres."),
        ("minus 40 celsius in fahrenheit", "-40 degrees Celsius is -40 degrees Fahrenheit."),
        ("how many feet are in a mile", "1 mile is 5,280 feet."),
        ("how tall is 180 cm in feet", "180 centimetres is 5.906 feet."),
    ],
)
def test_units(asked: str, said: str) -> None:
    assert answer(asked) == said


@pytest.mark.parametrize(
    ("asked", "said"),
    [
        ("How many days until Christmas?", "361 days, until Saturday 25 December 2027."),
        ("How long till the 14th of July?", "197 days, until Wednesday 14 July 2027."),
        ("Combien de jours avant Noël ?", "361 jours, jusqu'au samedi 25 décembre 2027."),
        ("C'est dans combien de temps le 14 juillet ?", "197 jours, jusqu'au mercredi 14 juillet 2027."),
        ("How many days until New Year's Eve", "2 days, until Thursday 31 December 2026."),
        ("What date is it in 90 days?", "In 90 days it will be Monday 29 March 2027."),
        ("On sera le combien dans 90 jours ?", "Dans 90 jours, on sera le lundi 29 mars 2027."),
        ("What's three weeks from Friday?", "That is Friday 22 January 2027."),
        ("Trois semaines après vendredi, ça fait quelle date ?", "Ça fait le vendredi 22 janvier 2027."),
        ("What day of the week was 5 March 1990?", "5 March 1990 was a Monday."),
        ("Le 5 mars 1990, c'était quel jour ?", "Le 5 mars 1990 était un lundi."),
        ("What day is the 1st of May?", "1 May 2027 is a Saturday."),
        ("Ça tombe quel jour le 1er mai ?", "Le 1er mai 2027 est un samedi."),
        ("How long is it from 9:20 to 5:45?", "8 hours and 25 minutes."),
        ("How many hours did I work, 8:30 to 6?", "9 hours and 30 minutes."),
        ("De 9 h 20 à 17 h 45, ça fait combien d'heures ?", "8 heures et 25 minutes."),
        ("De 8 h 30 à 18 h, ça fait combien ?", "9 heures et 30 minutes."),
        ("when is Easter", "Easter is on Sunday 28 March 2027."),
        ("What was the date 10 days ago", "10 days ago it was Saturday 19 December 2026."),
        ("how many days between 1 March and 15 April", "45 days."),
        ("what week number is it", "It is week 53."),
        ("what's the date next Friday", "That is Friday 1 January 2027."),
        ("What day is it tomorrow?", "Tomorrow is Wednesday 30 December 2026."),
        ("what's tomorrow's date", "Tomorrow is Wednesday 30 December 2026."),
        ("On sera quel jour demain ?", "Demain, on sera le mercredi 30 décembre 2026."),
        ("what day is Christmas this year", "25 December 2027 is a Saturday."),
        ("two weeks from now", "That is Tuesday 12 January 2027."),
        ("How many days since 1 December 2026", "28 days since Tuesday 1 December 2026."),
    ],
)
def test_dates(asked: str, said: str) -> None:
    assert answer(asked) == said


@pytest.mark.parametrize(
    ("asked", "said"),
    [
        ("What time is it?", "It is 7:40 am."),
        ("Do you have the time?", "It is 7:40 am."),
        ("Quelle heure est-il ?", "Il est 7 h 40."),
        ("T'as l'heure ?", "Il est 7 h 40."),
        ("Il est quelle heure là ?", "Il est 7 h 40."),
        ("What's the date today?", "Today is Tuesday 29 December 2026."),
        ("What day is it?", "Today is Tuesday 29 December 2026."),
        ("On est le combien ?", "On est le mardi 29 décembre 2026."),
        ("Quel jour on est ?", "On est le mardi 29 décembre 2026."),
        ("What time is it in Tokyo?", "In Tokyo it is 3:40 pm."),
        ("Quelle heure est-il à Tokyo ?", "À Tokyo, il est 15 h 40."),
        ("Is it late in New York?", "In New York it is 1:40 am."),
        ("Il est tard à New York ?", "À New York, il est 1 h 40."),
        ("what's the time in San Francisco right now", "In San Francisco it is 10:40 pm on Monday."),
        ("time in New Zealand", "In New Zealand it is 7:40 pm."),
        ("what time will it be in 3 hours", "It will be 10:40 am."),
        ("il sera quelle heure dans 45 minutes", "Il sera 8 h 25."),
        ("what's the time difference between Paris and New York", "New York is 6 hours behind Paris."),
        ("décalage horaire entre Paris et Tokyo", "Tokyo a 8 heures d'avance sur Paris."),
        ("time difference between London and Lisbon", "It is the same time in both."),
    ],
)
def test_the_time_and_the_date(asked: str, said: str) -> None:
    assert answer(asked) == said


@pytest.mark.parametrize(
    "asked",
    [
        "",
        "open the calculator",
        "what is the capital of France",
        "add 3 rows to the table",
        "divide the text into 2 columns",
        "How much is 100 dollars in euros?",
        "50 livres sterling, ça fait combien en euros ?",
        "remind me in 90 days to call the bank",
        "set a timer for 3 hours",
        "what day is the meeting",
        "how many days until the conference",
        "what time is it in the video",
        "what time is my appointment",
        "type 48 times 17 into the calculator",
        "convert this file to pdf",
        "48",
        "page 3 of 10",
        "the time",
        "9 ** 9 ** 9",
        "2 to the power of 999999",
        "scroll down 3 times",
        "press tab 4 times",
        "how many people are in the meeting",
        "2026-12-29",
        "call 555-0100",
        "1/2",
    ],
)
def test_other_requests_are_left_alone(asked: str) -> None:
    assert answer(asked) == ""


def test_the_sum_as_it_was_understood_is_shown() -> None:
    found = sums.answer("what's 48 times 17", NOW)
    assert found is not None
    assert found.detail == "48 × 17 = 816"
    assert not found.french


def test_a_huge_sum_ends_quickly() -> None:
    assert answer("what is " + " plus ".join(["1"] * 2000)) == ""
    assert answer("9" * 400 + " times 9") == ""


@pytest.mark.parametrize(
    ("said", "text"),
    [
        ("the bill is eighty six dollars and there's four of us, how much each?",
         "86 dollars between 4 is 21.50 dollars each."),
        ("the bill's 90 euros, there are 3 of us, what does everyone pay", "90 euros between 3 is 30 euros each."),
        ("on est cinq et l'addition fait cent douze euros, ça fait combien chacun ?",
         "112 euros à 5, ça fait 22,40 euros chacun."),
        ("what day of the week does March the fourteenth fall on", "14 March 2027 is a Sunday."),
        ("what day is the twenty first of May", "21 May 2027 is a Friday."),
        ("the bill's ninety six quid and there's four of us how much each", "96 pounds between 4 is 24 pounds each."),
        ("dinner was eighty six fifty, split four ways, what's that each", "86.50 between 4 is 21.63 each."),
        ("the recipe says three fifty fahrenheit, what's that in celsius",
         "350 degrees Fahrenheit is 176.7 degrees Celsius."),
        ("trois cent cinquante Fahrenheit ça fait combien en degrés chez nous",
         "350 degrés Fahrenheit, ça fait 176,7 degrés Celsius."),
        ("the recipe says 350 fahrenheit, what's that in celsius?",
         "350 degrees Fahrenheit is 176.7 degrees Celsius."),
    ],
)  # fmt: skip
def test_the_way_people_really_ask(said: str, text: str) -> None:
    found = sums.answer(said, NOW)
    assert found is not None
    assert found.text == text


@pytest.mark.parametrize(
    ("said", "text"),
    [
        ("t'aurais pas l'heure s'il te plaît", "Il est"),
        ("il est quelle heure j'ai un train à prendre moi", "Il est"),
        ("oh là là il est quelle heure", "Il est"),
        ("my watch died, what's the clock say", "It is"),
        ("how late is it", "It is"),
        ("let me know the time", "It is"),
        ("alexa what time is it", "It is"),
        ("could you please let me know the time", "It is"),
        ("dis-moi l'heure", "Il est"),
        ("dites-moi l'heure", "Il est"),
        ("dit moi l'heure", "Il est"),
        ("dis-moi quelle heure il est", "Il est"),
        ("indique-moi l'heure s'il te plaît", "Il est"),
        ("à Montréal là maintenant il est quelle heure", "À Montréal"),
        ("le quatorze juillet ça tombe quel jour de la semaine cette année", "Le 14 juillet"),
    ],
)
def test_the_time_is_asked_in_many_ways(said: str, text: str) -> None:
    found = sums.asked(said, NOW)
    assert found is not None
    assert found.text.startswith(text)


@pytest.mark.parametrize(
    "said",
    [
        "the bill is 86 dollars and there's four of us",
        "the bill is 86 dollars, write to Anna how much each",
        "how much each",
        "pay the bill of 86 dollars for four people",
        "the second of three files",
    ],
)
def test_half_a_bill_is_no_sum(said: str) -> None:
    assert sums.answer(said, NOW) is None

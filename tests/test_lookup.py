"""Requests for the web: which site, which words, and what is none of its business."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from openskydive import lookup, questions
from openskydive.policy import Policy, Tier
from openskydive.when import fold

APPS = {"spotify", "chess", "minecraft", "settings"}


def is_app(name: str) -> bool:
    return name.casefold() in APPS


# site | the words that are searched for | how it is said, one or more
SEARCHES = """
YouTube | lofi beats | search YouTube for lofi beats ; look on YouTube for lofi beats ; search lofi beats on YouTube ;
  find me lofi beats on youtube ; cherche lofi beats sur YouTube ;
  Could you search for lofi beats on YouTube please? ;
  go on YouTube and search for lofi beats ; va sur YouTube et cherche lofi beats ; recherche sur youtube lofi beats ;
  open YouTube and look up lofi beats ; show me lofi beats on YouTube ; fais une recherche YouTube sur lofi beats
Amazon | usb c cable | search Amazon for a usb c cable ; find a usb c cable on Amazon ;
  cherche un usb c cable sur Amazon ;
  look up usb c cable on amazon
Wikipedia | Marie Curie | search Wikipedia for Marie Curie ; look up Marie Curie on Wikipedia ;
  cherche Marie Curie sur Wikipédia ; Marie Curie on Wikipedia
Google Maps | sushi restaurants | search Google Maps for sushi restaurants ; find sushi restaurants on the map ;
  show me sushi restaurants on Google Maps ; montre-moi sushi restaurants sur la carte ;
  cherche sushi restaurants sur Maps
Google Maps | pharmacy near me | find a pharmacy near me ; pharmacy near me ; is there a pharmacy near me?
Google Maps | nearest pharmacy | where is the nearest pharmacy ; hey, where's the nearest pharmacy?
Google Maps | pharmacy nearby | is there a pharmacy nearby ; are there any pharmacy nearby
Google Maps | pharmacie la plus proche | où est la pharmacie la plus proche ; trouve la pharmacie la plus proche
Google Maps | pharmacie dans le coin | il y a une pharmacie dans le coin ? ; trouve une pharmacie dans le coin ;
  y a une pharmacie dans le coin ?
Google Images | red pandas | show me pictures of red pandas ; search for images of red pandas ;
  find pictures of red pandas ;
  montre-moi des photos de red pandas ; cherche des images de red pandas
Google | best pizza dough recipe | search the web for best pizza dough recipe ;
  search for best pizza dough recipe online ;
  look up best pizza dough recipe ; cherche best pizza dough recipe sur internet ; google best pizza dough recipe ;
  look best pizza dough recipe up online ; do a google search for best pizza dough recipe ;
  fais une recherche sur best pizza dough recipe ; look up online best pizza dough recipe
Google | how to wash and dry a wool sweater | google how to wash and dry a wool sweater
Reddit | mechanical keyboards | search reddit for mechanical keyboards
Google | how to tie a tie | search up how to tie a tie
YouTube | how to tie a tie | YouTube how to tie a tie
YouTube | video on how to change a tire | find a video on how to change a tire ;
  show me a video on how to change a tire
YouTube | vidéo sur les volcans | cherche une vidéo sur les volcans ; trouve-moi une vidéo sur les volcans
Google | recipe for carbonara | show me a recipe for carbonara ; find me a recipe for carbonara ; recipe for carbonara
Google | recette de carbonara | trouve une recette de carbonara ; je cherche une recette de carbonara
Google | flights to Lisbon | look for flights to Lisbon ; find me some flights to Lisbon ; flights to Lisbon
Google | vols pour Lisbonne | cherche des vols pour Lisbonne
Google | cheap hotel in Rome | find me a cheap hotel in Rome ; look for a cheap hotel in Rome
Google | paroles de La Mer | trouve les paroles de La Mer ; paroles de La Mer
Google Images | Venise | photos de Venise ; pictures of Venise
Amazon | birthday present for my mum | find me a birthday present for my mum on Amazon
GitHub | screen reader | search github for screen reader
eBay | film camera | find a film camera on ebay
Netflix | space documentaries | search Netflix for space documentaries
Spotify | miles davis | search Spotify for miles davis ; find Miles Davis on Spotify
"""


def _rows(table: str) -> list[tuple[str, str, str]]:
    rows = []
    for line in table.strip().replace("\n  ", " ").splitlines():
        site, about, said = (part.strip() for part in line.split(" | ", 2))
        rows += [(site, about, one.strip()) for one in said.split(" ; ")]
    return rows


@pytest.mark.parametrize(("site", "about", "said"), _rows(SEARCHES))
def test_a_search_on_a_site_is_understood(site: str, about: str, said: str) -> None:
    found = lookup.wanted(said, is_app)
    assert found is not None, said
    assert (found.site, fold(found.about)) == (site, fold(about))
    assert found.kind == "results"
    # Only the owner's own words reach the site.
    assert Policy(said).search(found.site, found.about).tier is Tier.RUN
    assert urlsplit(found.url).scheme == "https"


@pytest.mark.parametrize(
    ("said", "to", "start", "how"),
    [
        ("directions to the airport", "the airport", "", ""),
        ("Give me directions to Central Park from Times Square", "Central Park", "Times Square", ""),
        ("how do I get to the Louvre by metro?", "the Louvre", "", "transit"),
        ("navigate to 10 Downing Street", "10 Downing Street", "", ""),
        ("what's the fastest way to the station on foot", "the station", "", "walking"),
        ("how far is it to Lyon", "Lyon", "", ""),
        ("how long does it take to drive to Boston from New York", "Boston", "New York", "driving"),
        ("itinéraire pour la gare", "la gare", "", ""),
        (
            "comment aller à la tour Eiffel depuis la gare du Nord en métro",
            "la tour Eiffel",
            "la gare du Nord",
            "transit",
        ),
        ("comment je vais à Lyon en voiture ?", "Lyon", "", "driving"),
        ("c'est quoi le chemin pour aller à Orly", "Orly", "", ""),
        ("combien de temps pour aller à Bruxelles en train", "Bruxelles", "", "transit"),
        ("how long is the drive to Bath", "Bath", "", "driving"),
    ],
)
def test_the_way_to_a_place(said: str, to: str, start: str, how: str) -> None:
    found = lookup.wanted(said, is_app)
    assert found is not None and found.kind == "directions" and found.site == "Google Maps"
    query = parse_qs(urlsplit(found.url).query)
    assert query["destination"] == [to]
    assert query.get("origin", [""]) == [start] and query.get("travelmode", [""]) == [how]


@pytest.mark.parametrize(
    "said",
    [
        "what's the weather like?",
        "what's the weather in Paris tomorrow",
        "Is it cold outside?",
        "how hot is it right now",
        "will it rain this weekend",
        "is it going to snow tomorrow?",
        "do I need an umbrella today",
        "weather forecast for Tokyo",
        "Quel temps fait-il ?",
        "il fait combien dehors",
        "quel temps il fera demain à Lyon",
        "est-ce qu'il va pleuvoir demain",
        "la météo de demain",
        "météo à Marseille ce week-end",
        "tell me the weather please",
        "what's the weather gonna be like on Saturday",
        "temperature in Oslo",
        "quel temps demain",
        "ça va être quoi le temps demain",
        "what's it like outside",
        "is it snowing in the Alps",
        "will I need a coat tonight",
    ],
)
def test_the_weather_is_looked_up_and_read(said: str) -> None:
    found = lookup.wanted(said, is_app)
    assert found is not None and found.kind == "weather" and found.site == "Google"
    assert Policy(said).search(found.site, found.about).tier is Tier.RUN


@pytest.mark.parametrize(
    ("said", "site", "about"),
    [
        ("play some jazz", "", "jazz"),
        ("Play Bohemian Rhapsody by Queen", "", "Bohemian Rhapsody by Queen"),
        ("play Despacito on YouTube", "YouTube", "Despacito"),
        ("put on some relaxing music", "", "relaxing music"),
        ("play the album Kind of Blue on Spotify", "Spotify", "album Kind of Blue"),
        ("I want to listen to Daft Punk", "", "Daft Punk"),
        ("mets du jazz", "", "jazz"),
        ("mets-moi de la musique douce", "", "musique douce"),
        ("joue Clair de lune de Debussy", "", "Clair de lune de Debussy"),
        ("lance une playlist de Noël sur YouTube", "YouTube", "playlist de Noël"),
        ("je veux écouter Stromae", "", "Stromae"),
        ("j'ai envie d'écouter du Stromae là", "", "Stromae"),
        ("play something by the Beatles", "", "the Beatles"),
        ("I want to listen to something calm", "", "calm"),
        ("j'ai envie d'écouter un truc calme", "", "calme"),
        ("put on Billie Eilish", "", "Billie Eilish"),
        ("mets Billie Eilish", "", "Billie Eilish"),
        ("passe-moi du Brassens", "", "Brassens"),
        ("put on some Daft Punk", "", "Daft Punk"),
        ("lance Radiohead sur Spotify", "Spotify", "Radiohead"),
        ("play a relaxing rain sound", "", "relaxing rain sound"),
        ("play a video about black holes", "YouTube", "video about black holes"),
        ("put on a cooking video", "YouTube", "cooking video"),
        ("mets une vidéo de cuisine", "YouTube", "vidéo de cuisine"),
        ("I want to watch a video about black holes", "YouTube", "video about black holes"),
        ("play the trailer for Dune on YouTube", "YouTube", "the trailer for Dune"),
    ],
)
def test_music_is_looked_for_where_it_was_named(said: str, site: str, about: str) -> None:
    found = lookup.wanted(said, is_app)
    assert found is not None and found.kind == "play"
    assert (found.site, found.about) == (site, about)


QUESTIONS = """
who invented the bicycle | who won the world cup in 1998 | who is Marie Curie | who wrote Les Misérables |
what's the capital of Peru | what is the population of Norway | what is photosynthesis | what does ephemeral mean |
how tall is Mount Everest | how old is Paul McCartney | how many calories in a banana |
how far is Mars from the sun | how far is the moon |
what's the best way to remove a wine stain | ça coûte combien un vol pour Rome | what does CPU stand for |
how long does it take to boil an egg | is it safe to eat raw salmon |
what temperature should chicken be cooked at | c'est qui le président du Brésil | il y a combien d'habitants à Lyon |
quand est-ce que la guerre a fini | hey google who invented the bicycle |
qui chante La Vie en rose | what language do they speak in Brazil |
how do I get rid of fruit flies | how do I bake sourdough bread | comment enlever une tache de vin |
what's the loudest animal on earth | why does blue light keep people awake | translate where is my bag into French |
I've got a long drive tomorrow, what do truckers do to stay awake | what does the word ubiquitous mean |
how do you say thank you in Italian | how do you spell necessary | translate where is the station into French |
why is the sky blue | why do cats purr | when is Easter | when was the Eiffel Tower built |
when does Arsenal play next |
where was Mozart born | what time is it in Tokyo | what was the score of the Arsenal game |
how much is a flight to Rome |
what's the exchange rate for the dollar | another word for happy | define ephemeral | is a tomato a fruit |
tell me who invented the bicycle | do you know how tall Mount Everest is | what year did the Titanic sink |
quelle est la hauteur de la tour Eiffel | qui a inventé le vélo | pourquoi le ciel est bleu | c'est quand Pâques |
c'est quoi la capitale du Pérou | ça veut dire quoi éphémère | comment dit-on merci en italien |
comment ça s'écrit nécessaire | combien de calories dans une banane | c'est quand le prochain match du PSG |
quelle heure est-il à Tokyo | quel âge a Paul McCartney | traduis où est la gare en anglais |
trouve-moi un synonyme de content | en quelle année a coulé le Titanic | combien mesure la tour Eiffel
"""
NEWS = (
    "what's in the news | what's the news today | any headlines today? | quoi de neuf dans l'actualité ? | "
    "montre-moi les infos | mets les infos | play the news | i want to hear the news | play cnn news | "
    "i want to hear the news on politics | hey siri what's the latest news | joue les infos | "
    "je veux écouter les actualités | what is the latest news update"
)


@pytest.mark.parametrize("said", [one.strip() for one in QUESTIONS.replace("\n", " ").split("|")])
def test_a_question_about_the_world_is_answered_from_the_web(said: str) -> None:
    found = lookup.wanted(said, is_app)
    assert found is not None and (found.kind, found.site) == ("facts", "Google")
    assert Policy(said).search(found.site, found.about).tier is Tier.RUN


@pytest.mark.parametrize("said", [one.strip() for one in NEWS.split("|")])
def test_the_news_are_read(said: str) -> None:
    found = lookup.wanted(said, is_app)
    assert found is not None and (found.kind, found.site) == ("facts", "Google News")
    assert Policy(said).search(found.site, found.about).tier is Tier.RUN


# Questions about this computer, the screen, the owner or OpenSkyDive itself; the web must never see them.
HERE = """
what is this | what's on my screen | what does this button do | what does the error say | who sent the last email |
who sent this | what is the total | what's the title of this page | what is selected |
how many files are in this folder |
how many unread emails do I have | what's my IP address | how much memory is free |
how much space is left on the disk |
what's the battery at | how old is this computer | what can you do | who are you | what is your name | how are you |
what did you just do | why did you do that | what do you see | what's the date | what time is it | what day is it |
when is my next meeting | who is calling | what's the name of the open file | what is in the clipboard |
where are my keys |
where is the save button | what does it say | what does the third paragraph say | how many rows are in the table |
what is the subject of the email | what windows are open | which app is using the most memory | what is the volume |
how do I take a screenshot | how do I change the font | how do I save this | how long is left | why is it so slow |
why is my computer slow | when does the timer end | what's playing | who sings this | what song is this |
what is the price of the second item | what's the answer to question three | what does the page say about refunds |
is the door closed | is it on | is Spotify open | is the wifi on | what did Anna write |
what's the status of the build |
c'est quoi ça | qu'est-ce qui est écrit là | combien il me reste de batterie | c'est quoi mon adresse IP |
quel est le total | qui m'a écrit | combien de fichiers dans ce dossier | c'est quoi cette fenêtre | tu es qui |
qu'est-ce que tu vois | c'est quoi le mot de passe du wifi | quelle heure est-il | on est quel jour |
comment je fais ça |
c'est quand ma réunion | où est le bouton enregistrer | pourquoi ça marche pas | quelle est la taille du fichier |
c'est quoi le titre de la page | combien de mails non lus | qu'est-ce qui est sélectionné |
ça veut dire quoi ce message |
what does the total say | when is Marek's birthday | when is the dentist | how do I make a backup |
why is the internet slow | why is there a red light on the router | how much is in the savings account |
what's the plan for today |
how many words are in the letter to the bank | what does the letter from the bank say | how do I make a new folder |
how do I print double sided | how do I make the text bold | comment enlever le mot de passe |
how long does it take to install the update |
what is shown | what is the address of the website | what is the new name | what is the total amount |
what's in the trash | why is there no audio | the fan's going mental, what's hogging the processor |
pourquoi il rame comme ça ce PC | mon neveu veut savoir combien j'ai de RAM | translate this page to French |
translate this paragraph to English | translate the email into French | traduis ce texte en anglais |
what did Marek say in Outlook | what does the prix macro do | what is main.py | why do the tests fail |
pourquoi les tests échouent | when does the lease end | what is the termination notice | how many guests |
what colour is the car in the picture | what time is it in the video | dans quelle langue |
quel doit être le nouveau nom |
c'est quoi l'adresse du resto de samedi déjà | quel agent travaille | dis-moi quand le chargement disparaît |
tell me when the download is finished | combien de temps reste-t-il pour les pâtes | ça fait combien de temps |
qu'est-ce qui est ouvert | c'était quoi le site d'hier | qu'est-ce qui se lance au démarrage | how much each |
what is the password for the wifi | who invited me to the meeting | what is the deadline in the contract
"""


@pytest.mark.parametrize("said", [one.strip() for one in HERE.replace("\n", " ").split("|")])
def test_a_question_about_this_computer_never_reaches_the_web(said: str) -> None:
    assert lookup.wanted(said, is_app) is None


NEITHER = """
search for my CV | find my budget file | search this page for prices | search for errors in this document |
search for the word contract | look for the save button | find and replace red with blue |
search my emails for invoice |
search YouTube | open YouTube | open Amazon | find my orders on Amazon | search my photos on Google Drive |
search for shoes | is it hot in the CPU | how do I get to know people | look up from your work |
mets Do Not Disturb | put on Airplane Mode | mets Google Chrome | mets le Bluetooth | play a video |
play the video about cats |
put the video on YouTube | mets ma vidéo sur YouTube | show me the reviews on this page |
find the recipe in my documents |
cherche la facture dans mes mails | cherche mon CV | cherche le mot contrat |
write that I searched YouTube for cats | send Anna the video from YouTube | is YouTube down |
how do I get to the settings | how do I get to the next page | navigate to the downloads folder | take me to the top |
how do I get to the desktop | the best way to save | how far is it to the end of the page | the way to do this |
directions |
open the weather app | the weather was bad so I stayed home | write that it will rain tomorrow |
is it cold in the fridge | what's the temperature of my processor | change the weather widget to Paris |
play | play it | play the video | play the next song | play that again | play chess | play the first one |
play a game |
play from the beginning | play the recording | play Minecraft | lecture | joue | mets en pause | mets la vidéo |
mets le son plus fort | mets le mode sombre | mets la fenêtre à gauche | mets 10 minutes | mets un titre au document |
mets ça sur YouTube | put the letter in the folder | put on the night light | put on do not disturb |
listen to me | lance Excel | lance le minuteur | lance la vidéo | show me my pictures |
show me pictures from last summer |
montre-moi mes photos | show me the pictures folder | put the picture of the cat on the slide |
paste the pictures of the house | what wifi networks can you see around here |
what wifi networks are there around here |
y a quoi comme réseaux wifi dans le coin | y a les gosses qui traînent dans le coin |
passe au morceau d'après | mets les chansons dans le désordre | mets-moi les chansons en aléatoire |
shuffle my songs |
play my songs in random order | joue le rôle d'un recruteur | play the role of a recruiter |
mets la musique en pause |
search Google for flights to Tokyo and tell me what you find |
search the web for a pancake recipe and write it into Notepad |
google the opening hours of the Louvre and note them down in Notepad |
look up a city on Wikipedia and open the first article |
cherche sur Wikipédia la hauteur de la tour Eiffel et envoie-la par mail à Marc | look it up on Wikipedia |
Google Chrome | open Google Drive | google docs | search YouTube for cats and play the first one | look up |
look up Anna's number in my contacts | google | je veux écouter |
start house cleaning | google please set an alarm | google can you tell me a joke | hey google can you tell me a joke |
éteindre les lumières les plus proches | commander chez la pizzeria la plus proche | call the nearest pizza place |
play twenty questions | i want to hear a joke | joue le plus fort | mettre la musique en sourdine |
start the radio now on low volume | ok google turn the volume up |
google find the new email address for Bill that I added Friday |
google trouve la nouvelle adresse e-mail pour Bill que j'ai ajoutée vendredi
"""


@pytest.mark.parametrize("said", [one.strip() for one in NEITHER.replace("\n", " ").split("|")])
def test_other_requests_are_left_alone(said: str) -> None:
    assert lookup.wanted(said, is_app) is None


def test_a_secret_is_never_searched_for() -> None:
    said = "search google for my password hunter2"
    found = lookup.wanted(said, is_app)
    assert found is None or Policy(said).search(found.site, found.about).tier is Tier.REFUSE
    key = "search YouTube for sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"
    found = lookup.wanted(key, is_app)
    assert found is not None and Policy(key).search(found.site, found.about).tier is Tier.REFUSE


def test_words_cannot_change_the_address() -> None:
    found = lookup.wanted("search YouTube for cats&list=evil#top ../../account", is_app)
    assert found is not None
    parts = urlsplit(found.url)
    assert parts.hostname == "www.youtube.com" and parts.path == "/results" and not parts.fragment
    assert list(parse_qs(parts.query)) == ["search_query"]


@pytest.mark.parametrize(
    ("country", "host"),
    [("FR", "www.amazon.fr"), ("GB", "www.amazon.co.uk"), ("US", "www.amazon.com"), ("", "www.amazon.com")],
)
def test_a_shop_is_the_one_of_the_country(country: str, host: str) -> None:
    found = lookup.wanted("search Amazon for a kettle", is_app, country=country)
    assert found is not None and urlsplit(found.url).hostname == host


def test_french_words_go_to_the_french_wikipedia() -> None:
    found = lookup.wanted("cherche les volcans sur Wikipédia", is_app)
    assert found is not None and urlsplit(found.url).hostname == "fr.wikipedia.org" and found.french


# Asked by real people to their voice assistants; only their own calendar, lists and contacts have the answers.
PRIVATE = """
what is the theme of the party ; what is the dress code for tonight ; who is going to the party ;
what's scheduled for the next three hours ; what is planned today ;
how many people are coming to tonight's dinner party ;
what is the address for the event on the first of January ; what are all the upcoming events ;
what are the list of things to buy today ; how many lists are open ; what kind of lists are there ;
what's still on the list ; what is included in the tour's list ; what's the schedule for today ;
what is John Doe's address ; what is Mary Smith's telephone number ; what's Jesse's number ;
what is the address of Tara John ; what is the job title of Jan Medvesek ; how old is Joanne ; any news from Agnes ;
quel est le thème de la fête ; quels sont les événements à venir ; quel est le code vestimentaire pour la fête ;
qu'est-ce qu'il y a sur la liste ; combien de listes sont ouvertes ; quel est le prochain événement prévu ;
quelle est l'adresse de John Doe ; quel âge a Joanne ; quels sont les travaux à faire aujourd'hui ;
quel jour est le jour de paie
"""


@pytest.mark.parametrize("said", [said.strip() for said in PRIVATE.split(";")])
def test_what_only_the_owner_can_know_never_reaches_the_web(said: str) -> None:
    assert lookup.wanted(said, is_app) is None


@pytest.mark.parametrize(
    ("said", "topic"),
    [
        ("give me the latest business news", "business news"),
        ("what are the top headlines from Reuters", "Reuters"),
        ("sports news from Australia", "sports news from Australia"),
        ("any news from the BBC", "the BBC"),
        ("any fresh news on the election today", "the election"),
        ("quelles sont les dernières nouvelles sur le Brésil", "le Brésil"),
        ("donne-moi l'actualité sportive", "actualité sportive"),
    ],
)
def test_the_subject_of_the_news_is_looked_for(said: str, topic: str) -> None:
    found = lookup.wanted(said, is_app)
    assert found is not None and (found.site, found.about) == ("Google News", topic)


NO_NEWS = """
good news, the build passed | share the news with Anna | send the news to Paul | notify me about news on Brazil |
alert me when there is news about Brazil | any news from Agnes | any news about my order | close the news tab |
the news page is slow | open the news app | write a news story about cats | read the news article on the screen |
turn off news notifications | delete the news folder | stop the news | bonne nouvelle, c'est fini | ferme les infos |
envoie les infos à Paul | what is new on the screen | any updates on the download | des nouvelles de Paul |
create a new headline | make the headline bigger | change the headline | mets une nouvelle ligne |
montre-moi les nouvelles photos | donne-moi les infos du fichier | show me the info of this file |
summarise the news and mail it to Anna | print the news
"""


@pytest.mark.parametrize("said", [one.strip() for one in NO_NEWS.replace("\n", " ").split("|")])
def test_what_only_mentions_news_is_left_alone(said: str) -> None:
    found = lookup.wanted(said, is_app)
    assert found is None or found.site != "Google News", found


@pytest.mark.parametrize(
    ("said", "about"),
    [
        ("play BBC Radio One", "BBC Radio One"),
        ("play channel one radio", "channel one radio"),
        ("play Song Number One by Fun Factory", "Song Number One by Fun Factory"),
    ],
)
def test_one_can_be_part_of_a_name(said: str, about: str) -> None:
    found = lookup.wanted(said, is_app)
    assert found is not None and (found.kind, found.about) == ("play", about)


@pytest.mark.parametrize("said", ["play the other one", "play this one", "play the red one", "play one"])
def test_one_alone_is_no_music(said: str) -> None:
    assert lookup.wanted(said, is_app) is None


@pytest.mark.parametrize(
    "said",
    [
        "définir éphémère pour moi",
        "définis le mot ubiquité",
        "donne-moi la définition de photosynthèse",
        "que signifie éphémère",
        "quelle est la définition du mot nonchalant",
    ],
)
def test_a_word_is_explained(said: str) -> None:
    found = lookup.wanted(said, is_app)
    assert found is not None and (found.kind, found.site) == ("facts", "Google")


@pytest.mark.parametrize(
    "said",
    [
        "définir le volume à trente",
        "définir une alarme pour huit heures",
        "définir la luminosité",
        "définis le fond d'écran",
        "définir ça",
        "définis la zone d'impression",
        "définir la marge à deux centimètres",
    ],
)
def test_a_setting_is_not_explained(said: str) -> None:
    assert lookup.wanted(said, is_app) is None


# Only somebody who sees the mail, the table or the calendar knows what these stand for; the site would get the words.
THINGS_HERE = """
directions to the address in the email | itinéraire vers l'adresse dans le mail | google the name on the invoice |
google the highlighted sentence | search google for the clipboard | cherche sur Google le nom dans le mail |
look up the first name in the table | find flights in the emails | directions to the address in the invitation |
search YouTube for the song in the message | google the selected word | cherche sur Google le mot sélectionné |
google what I copied | recherche sur Google ce que j'ai copié | look up the company on the business card |
search the web for the number on the receipt | google the title of the attachment |
cherche sur Google l'adresse de la facture | how do I get to the address on the invitation |
directions to the address | how do I get to the meeting | comment aller au rendez-vous | directions to my hotel |
how do I get to the clinic for my abortion | itinéraire vers mon hôtel | how far is it to my doctor |
directions from my house to the airport | show me photos of the kids | photos du bébé | show me pictures of mum |
photos des enfants | montre-moi des photos de maman | show me pictures of the baby at the beach |
show me photos of the family | directions to mum's house | show me pictures of dad |
play the voice memo from Claire | play the voice note | joue la note vocale | play the song in the email
"""


@pytest.mark.parametrize("said", [one.strip() for one in THINGS_HERE.replace("\n", " ").split("|")])
def test_what_points_at_the_owners_things_is_no_search(said: str) -> None:
    assert lookup.wanted(said, is_app) is None


@pytest.mark.parametrize(
    ("said", "about"),
    [
        ("google the periodic table", "the periodic table"),
        ("search google for how to copy text from the screen", "how to copy text from the screen"),
        ("google gift ideas for my wife", "gift ideas for my wife"),
        ("search YouTube for the kids are alright", "the kids are alright"),
        ("show me pictures of the family tree of the Tudors", "the family tree of the Tudors"),
        ("pictures of babies", "babies"),
        ("show me pictures of the dad jokes meme", "the dad jokes meme"),
        ("cherche sur Google le tableau périodique", "le tableau périodique"),
        ("directions to the airport", "the airport"),
        ("look up the best email app", "the best email app"),
    ],
)
def test_a_search_with_such_a_word_in_it_is_still_a_search(said: str, about: str) -> None:
    found = lookup.wanted(said, is_app)
    assert found is not None and found.about == about


@pytest.mark.parametrize(
    ("said", "about"),
    [
        ("put classic rock on", "classic rock"),
        ("put some jazz on please", "jazz"),
        ("put christmas music on", "christmas"),
    ],
)
def test_put_it_on_with_the_name_in_between(said: str, about: str) -> None:
    found = lookup.wanted(said, lambda _name: False)
    assert found is not None and found.kind == "play" and found.about.startswith(about)


@pytest.mark.parametrize(
    "said",
    [
        "google this error message",
        "search the web for this error",
        "google the name in Paul's email",
        "google the name on the invoice from Acme",
        "directions to the address Paul sent me",
        "directions to the address in Paul's email",
        "itinéraire vers l'adresse dans le mail de Paul",
        "itinéraire vers l'adresse que Paul m'a envoyée",
        "cherche cette erreur sur Google",
        "cherche ce message d'erreur sur internet",
        "google this number",
        "cherche ce numéro sur Google",
    ],
)
def test_what_stands_for_something_here_is_not_searched_word_for_word(said: str) -> None:
    assert lookup.wanted(said, lambda _name: False) is None


@pytest.mark.parametrize(
    "said",
    ["google error code 0x80070005", "google how to fix a paper jam", "search the web for cheap flights to Rome",
     "google the name of the first man on the moon", "directions to the Louvre", "google Paul Newman films",
     "google how to print a web page", "cherche une adresse de dentiste à Lyon sur Google"],
)  # fmt: skip
def test_what_stands_for_itself_is_searched(said: str) -> None:
    assert lookup.wanted(said, lambda _name: False) is not None


@pytest.mark.parametrize("said", ["put the christmas lights on", "put the metal lid on", "put the christmas tree on",
                                  "put the pop up blocker on"])  # fmt: skip
def test_a_thing_with_a_musical_word_is_no_music(said: str) -> None:
    assert lookup.wanted(said, lambda _name: False) is None


@pytest.mark.parametrize("said", ["put some christmas songs on", "put the jazz playlist on", "put classic rock on",
                                  "put some songs by Adele on"])  # fmt: skip
def test_music_with_the_name_in_between_still_plays(said: str) -> None:
    found = lookup.wanted(said, lambda _name: False)
    assert found is not None and found.kind == "play"


@pytest.mark.parametrize("said", ["put the kettle on", "put my coat on", "put the light on", "put a border on"])
def test_other_things_that_are_put_on(said: str) -> None:
    assert lookup.wanted(said, lambda _name: False) is None


@pytest.mark.parametrize(
    "said", ["qu'elle est la définition de sérendipité", "Quelle est la définition de sérendipité"]
)
def test_a_question_that_was_written_down_wrongly(said: str) -> None:
    found = lookup.wanted(said, lambda _name: False)
    assert found is not None and found.kind == "facts"


@pytest.mark.parametrize("said", ["when is the pay week", "quand est la semaine de paie", "when do I get my pay slip"])
def test_pay_is_private(said: str) -> None:
    assert lookup.wanted(said, lambda _name: False) is None


@pytest.mark.parametrize("said", ["status of current weather", "statut de la météo actuelle"])
def test_the_state_of_the_weather_is_no_build(said: str) -> None:
    assert not questions.points_here(said)

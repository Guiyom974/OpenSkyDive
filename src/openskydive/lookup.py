"""Understands requests for the web, without a model: a search on a named site, the way to a place, the weather, music.

"Search YouTube for lofi beats", "find a pharmacy near me", "directions to the airport", "is it going to rain
tomorrow?", "who invented the bicycle?" and "play some jazz", in English and French. :func:`wanted` returns a
:class:`Lookup`: the site, its address and the words that it will see. The addresses are fixed here and the words are
only ever filled in as a quoted value, so nothing that is said can lead to another site. The words are always the
owner's own; the policy checks that again and refuses anything that looks like a secret.

What is said about the owner's own things ("search for my CV", "photos of the kids", "the way to my hotel"), about
the page in front ("search this page for prices") or about something in a mail ("google the name on the invoice") is
left to others by returning ``None``. Which questions may leave the computer at all is decided in
:mod:`openskydive.questions`.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal
from urllib.parse import quote, urlencode

from openskydive import asides, questions
from openskydive.clarity import is_french
from openskydive.language import as_said
from openskydive.when import fold

log = logging.getLogger(__name__)

Kind = Literal["results", "directions", "weather", "facts", "play"]
MAX_ABOUT_WORDS = 14

# What people call a site: its name, its search address, and the one for French words if there is another.
_SITES: dict[str, tuple[str, str, str]] = {
    "youtube|you tube": ("YouTube", "https://www.youtube.com/results?search_query=", ""),
    "wikipedia": (
        "Wikipedia",
        "https://en.wikipedia.org/w/index.php?search=",
        "https://fr.wikipedia.org/w/index.php?search=",
    ),
    "amazon": ("Amazon", "https://www.amazon.{shop}/s?k=", ""),
    "ebay|e bay": ("eBay", "https://www.ebay.{auction}/sch/i.html?_nkw=", ""),
    "google maps?|maps|the maps?|a map|la carte|une carte|le plan": (
        "Google Maps",
        "https://www.google.com/maps/search/?api=1&query=",
        "",
    ),
    "google images?|google pictures|google photos search": (
        "Google Images",
        "https://www.google.com/search?udm=2&q=",
        "",
    ),
    "google news|google actualites|google actus": ("Google News", "https://news.google.com/search?q=", ""),
    "reddit": ("Reddit", "https://www.reddit.com/search/?q=", ""),
    "github|git hub": ("GitHub", "https://github.com/search?q=", ""),
    "stack ?overflow": ("Stack Overflow", "https://stackoverflow.com/search?q=", ""),
    "netflix": ("Netflix", "https://www.netflix.com/search?q=", ""),
    "spotify": ("Spotify", "https://open.spotify.com/search/", ""),
    "sound ?cloud": ("SoundCloud", "https://soundcloud.com/search?q=", ""),
    "deezer": ("Deezer", "https://www.deezer.com/search/", ""),
    "twitch": ("Twitch", "https://www.twitch.tv/search?term=", ""),
    "linkedin|linked in": ("LinkedIn", "https://www.linkedin.com/search/results/all/?keywords=", ""),
    "pinterest": ("Pinterest", "https://www.pinterest.com/search/pins/?q=", ""),
    "etsy": ("Etsy", "https://www.etsy.com/search?q=", ""),
    "imdb": ("IMDb", "https://www.imdb.com/find/?q=", ""),
    "bing": ("Bing", "https://www.bing.com/search?q=", ""),
    "duck ?duck ?go": ("DuckDuckGo", "https://duckduckgo.com/?q=", ""),
    "le ?bon ?coin": ("Leboncoin", "https://www.leboncoin.fr/recherche?text=", ""),
    "google": ("Google", "https://www.google.com/search?q=", ""),
}
# "The web" is searched with Google, but "search web design" is not a request to search the web for "design".
_THE_WEB = r"the (?:web|internet|net)|internet|le web|le net|la toile|the google"
_MUSIC_SITES = ("YouTube", "Spotify", "SoundCloud", "Deezer")
_SHOPS = {
    "GB": "co.uk", "FR": "fr", "DE": "de", "ES": "es", "IT": "it", "CA": "ca", "JP": "co.jp", "IN": "in",
    "AU": "com.au", "SG": "sg", "NL": "nl", "BE": "com.be", "SE": "se", "PL": "pl", "BR": "com.br",
    "MX": "com.mx", "AE": "ae",
    "IE": "ie",
}  # fmt: skip
_AUCTIONS = {
    "GB": "co.uk", "FR": "fr", "DE": "de", "ES": "es", "IT": "it", "CA": "ca", "AU": "com.au", "SG": "com.sg",
    "NL": "nl", "IE": "ie", "PL": "pl",
}  # fmt: skip

_SITE = rf"(?:(?P<site>{'|'.join(_SITES)})|(?P<web>{_THE_WEB}))"
_ON = r"(?:on|in|using|with|via|sur|dans|avec)"
_LOOK_FOR = (
    r"(?:search(?: for| up)?|look(?: up| for)?|find(?: me)?|get me|show me|pull up|bring up|check(?: for)?|google|"
    r"i m looking for|je cherche|cherche(?:r|s)?(?: moi)?|recherche(?:r|s)?(?: moi)?|trouve(?:r|s)?(?: moi)?|"
    r"montre(?:r)?(?: moi)?|affiche|regarde)"
)
_LOOK_THERE = (
    r"(?:(?:search|look|check|browse)(?: on| in| up on| through)?|(?:do|run|make) a (?:quick )?search (?:on|in)|"
    r"(?:cherche(?:r)?|recherche(?:r)?|regarde(?:r)?)(?: sur| dans)?|(?:fais|faire|"
    r"lance)(?: moi)? une recherche(?: sur)?)"
)
_THERE_AND_LOOK = re.compile(
    rf"(?:open|go(?: on| to| onto)?|launch|ouvre|va(?: sur)?|aller sur|lance) {_SITE},? "
    r"(?:and|et|then|and then|puis|to|pour)(?: (?:search|look|find)(?: up| for)?| "
    r"(?:y )?(?:cherche(?:r)?|recherche(?:r)?|trouve(?:r)?)(?: moi)?) (?P<q>.+)"
)
_ON_THE_SITE = re.compile(rf"{_LOOK_THERE} {_SITE}(?P<link> (?:for|about|sur|pour))? (?P<q>.+)")
_THIS_ON_THE_SITE = re.compile(rf"{_LOOK_FOR} (?P<q>.+) {_ON} {_SITE}")
_ONLINE = re.compile(rf"{_LOOK_FOR} (?P<q>.+?)(?: up)? (?:online|en ligne)")
_GOOGLE_IT = re.compile(
    r"(?:google(?! (?:chrome|drive|docs|sheets|slides|calendar|agenda|earth|translate|traduction|photos|meet|play|pay|"
    r"home|news|maps|account|keep|gemini|assistant)$)|(?:do|run) a (?:google|web) search (?:for|on|about)|"
    r"(?:look|search) up(?: online)?|(?:fais|faire|lance)(?: moi)? une recherche "
    r"(?:(?:google|internet|web|sur google|sur internet) )?sur) (?P<q>.+)"
)
_VIDEOS_OF = (
    r"(?P<q>(?:(?!(?:the|this|that|la|le|cette) )\S+ ){0,2}?(?:videos?|tutorials?|tutos?|trailers?|documentar(?:y|"
    r"ies)|documentaires?) "
    r"(?:about|on|of|for|showing|explaining|how|de|d|du|sur|pour|avec) .+|[a-z]+ (?:videos?|tutorials?))"
)
_WATCH = (
    r"(?:play|put on|watch|i (?:want|d like|would like|wanna) (?:to )?(?:watch|see)|let s watch|mets|met|mettre|lance|"
    r"joue|"
    r"regarder|(?:je (?:veux|voudrais)|j aimerais) (?:voir|regarder))(?: me| moi| nous)?"
)
_A = r"(?:a |an |some |une |un |des )"
_FIND_A_VIDEO = re.compile(rf"{_LOOK_FOR} {_A}{_VIDEOS_OF}|youtube (?P<q2>(?:how to|comment) .+)")
_PLAY_A_VIDEO = re.compile(rf"{_WATCH} {_A}{_VIDEOS_OF}(?: (?:on|sur) youtube)?")
# Things that nobody keeps on a computer, unless they say "the" or "my".
_WEB_THINGS = re.compile(
    rf"(?:{_LOOK_FOR} )?(?:{_A}|the best |the cheapest |les |le meilleur |la meilleure )?(?P<q>(?:(?!combien|how|a|un|"
    rf"une|the|le|la)\S+ ){{0,2}}?(?:recipes?|recettes?|"
    r"flights?|vols?|hotels?|train tickets?|billets? d(?:e train| avion)|concert tickets|lyrics|paroles|reviews?|"
    r"coupons?) "
    r"(?:for|to|of|in|from|about|with|without|pour|de|d|du|a|au|en|vers|avec|sans) .+)"
)
_KNOWN_ON = re.compile(r"(?P<q>.+) (?:on|sur) (?P<site>wikipedia)")
_PICTURES = re.compile(
    rf"(?:{_LOOK_FOR} (?:some |a few |a |an |the best |des |une |quelques )?(?:pictures?|photos?|images?|pics?)|"
    rf"pictures|photos|images) "
    r"(?:of|showing|de la|de l|du|des|de|d) (?P<q>.+)"
)
_WHERE = (
    r"(?:(?:find|show|get)(?: me)?|where s|where is|where are|is there|are there|i need|i m looking for|look for|"
    r"search for|trouve(?: moi)?|cherche(?: moi)?|ou est|ou sont|ou se trouve|(?:est ce qu )?(?:il )?y a(?! l[ea]s? )|"
    r"y a t il|"
    r"je cherche|montre(?: moi)?)"
)
_NEAREST = re.compile(
    # Without "find" or "where is", only a short name counts: "I left my keys around here" is no question.
    rf"(?:{_WHERE} |(?!(?:i|we|you|he|she|they|it|there|this|that|who|je|j|tu|il|elle|on|nous|vous|ils|elles|c|y|qui|"
    rf"put|"
    r"leave|keep|stay|park|move|wait|mets|laisse|reste|pose) )(?=(?:\S+ ){1,9}\S+$))"
    r"(?:the |a |an |any |some |un |une |des |le |la |les |l )?(?:"
    r"(?P<q1>(?:nearest|closest) .+)|(?P<q2>.+ (?:near me|nearby|near here|around here|close by|close to me|"
    r"in the (?:area|neighbou?rhood)|pres d ici|pres de moi|pres de chez moi|a proximite|dans le coin|"
    r"aux alentours|autour de moi|dans le quartier|(?:le|la|les) plus proches?(?: d ici| de (?:chez )?moi)?)))"
)
_NO_BUSINESS = re.compile(
    r"\b(?:my|mon|ma|mes|wi ?fi|bluetooth|networks?|reseaux?|devices?|appareils?|printers?|imprimantes?)\b"
)
_HOW = {
    "transit": r"(?:by|en|with|avec le|on the|par le) (?:the )?(?:bus|train|metro|subway|tube|tram|public transport|"
    r"transports?(?: en commun)?)",
    "walking": r"on foot|by foot|walking|a pied|en marchant",
    "driving": r"(?:by|en) (?:car|voiture)|driving",
    "bicycling": r"(?:by|a|en|on a) (?:bike|bicycle|velo)|cycling",
}
_FROM = r"(?: (?:from|starting (?:from|at)|depuis|en partant d[eu]?|a partir d[eu]?) (?P<start>.+?))?"
_DIRECTIONS = tuple(
    re.compile(pattern)
    for pattern in (
        rf"(?:(?:give|get|show|find|tell)(?: me)? )?(?:the |some )?(?:directions|route|way|quickest route) (?:to|"
        rf"for) (?P<to>.+?){_FROM}",
        r"(?:(?:give|get|show|find)(?: me)? )?(?:the )?(?:directions|route) from (?P<start>.+) to (?P<to>.+)",
        rf"how (?:do|can|would|should) (?:i|we|you) (?:get|go|drive|walk|travel)(?: from here)? to (?P<to>.+?){_FROM}",
        rf"(?:navigate|drive me|guide me) to (?P<to>.+?){_FROM}",
        r"(?:what s|what is|show me|find) the (?:best|fastest|quickest|shortest) (?:way|route) (?:to get )?to "
        rf"(?P<to>.+?){_FROM}",
        rf"how far (?:is it (?:to|from here to)|away is|is) (?P<to>.+?){_FROM}",
        r"how long (?:does|will|would) it take(?: me| us)? to (?:get|go|(?P<drive>drive)|(?P<walk>walk)) to "
        rf"(?P<to>.+?){_FROM}",
        rf"how long is the (?:(?P<drive>drive)|(?P<walk>walk)|trip|ride) to (?P<to>.+?){_FROM}",
        rf"(?:c est quoi |quel est )?(?:le |l )?(?:chemin|itineraire|trajet|meilleur chemin) pour aller (?:a|au|aux|"
        rf"chez|en) "
        rf"(?P<to>.+?){_FROM}",
        rf"(?:ca prend |il faut )?combien de temps (?:pour|il faut pour|ca prend pour) aller (?:a|au|aux|chez|en|"
        rf"jusqu a) "
        rf"(?P<to>.+?){_FROM}",
        rf"(?:(?:donne|montre|trouve)(?: moi)? )?(?:l |un |le )?(?:itineraire|chemin|trajet|route) (?:pour|vers|"
        rf"jusqu a|jusqu au)"
        rf"(?: aller (?:a|au|aux))? (?P<to>.+?){_FROM}",
        r"comment (?:est ce que )?(?:je (?:vais|fais pour aller|peux aller|me rends)|on (?:va|fait pour aller)|aller|"
        rf"se rendre|y aller) (?:a|au|aux|chez|en) (?P<to>.+?){_FROM}",
        rf"(?:emmene|guide|conduis)(?: moi)? (?:a|au|aux|jusqu a|jusqu au|vers|chez) (?P<to>.+?){_FROM}",
    )
)
# "How do I get to the settings" and "the next page" are ways on the screen.
_ON_THE_SCREEN = re.compile(
    r"\b(?:settings?|menus?|pages?|tabs?|desktop|folders?|files?|screens?|windows?|apps?|website|site|end|top|bottom|"
    r"beginning|next|previous|level|options?|panel|control|bios|safe mode|button|link|line|downloads?|documents?|"
    r"parametres?|reglages?|onglets?|bureau|dossiers?|fichiers?|ecran|fenetres?|appli(?:cation)?s?|bouton|lien|niveau|"
    r"suivante?|precedente?|faire)\b"
)
_NO_PLACE = re.compile(
    r"(?:do (?:this|that|it)|this|that|it|there|here|work out|know|sleep|bed|work|grips|you|him|her|them|"
    r"the (?:bottom|top|end) of)"
    r"\b.*|la|ca|cela|(?:the |la |le )?(?:moon|sun|stars|lune|soleil|mercury|venus|mars|jupiter|saturn|uranus|neptune|"
    r"pluto)\b.*"
)

# Places that only the owner's mail, calendar or address book knows.
_THEIR_PLACE = re.compile(
    r"\b(?:my|our|mon|ma|mes|notre|nos)\b|"
    r"^(?:the|this|that|l|cette|son|sa|leur) (?:address|adresse|place|spot|endroit|lieu)$|"
    r"^(?:the |this |that |next |le |la |l |les |un )*(?:(?:next|prochaine?) )?(?:meetings?|appointments?|interviews?|"
    r"events?|part(?:y|ies)|wedding|reunions?|rendez vous|rdv|entretiens?|evenements?|fetes?|mariage)$"
)
_KIN = r"(?:mum|mom|mummy|mommy|dad|daddy|grandma|grandpa|granny|maman|papa|mamie|papi|papy)"
_THE_FAMILY = (
    r"(?:the|du|de la|de l|des|les|le|la|l) (?:kids?|children|baby|babies|twins|wife|husband|family|grandkids|"
    r"grandchildren|parents|boys|girls|enfants?|bebes?|petite?s?|jumeaux|jumelles|famille|gosses|filles?|garcons?)"
)
_THEIR_PEOPLE = re.compile(
    rf"\b(?:{_KIN}|{_THE_FAMILY})(?:$| s\b| (?:at|in|on|from|with|and|last|this|when|a|au|aux|en|dans|sur|avec|et|"
    r"quand|chez) )"
)

_DAY = (
    r"(?:today|tomorrow|tonight|now|right now|this (?:morning|afternoon|evening|week|weekend)|next week|(?:on )?"
    r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|later|outside|out|out there|at the moment|"
    r"aujourd hui|demain|apres demain|ce soir|ce matin|cet apres midi|cette semaine|ce week ?end|maintenant|dehors|"
    r"en ce moment|(?:le |ce )?(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)|de demain|du jour|d aujourd hui|"
    r"du week ?end|de la semaine|tout a l heure|la)"
)
# "In the Alps" is a place with weather, "in the CPU" and "in the fridge" are not.
_THERE = (
    r"(?:(?:in|at|for|a|au|en|sur|de|pour|dans) (?!(?:the|le|la|les|my|this|here|mon|ma) (?!alps|alpes|mountains?|"
    r"montagnes?|north|"
    r"nord|south|sud|east|est|west|ouest|city|country|beach|village|bahamas|netherlands|philippines|us|uk|usa|evening|"
    r"morning|"
    r"afternoon|soir|matin|coming|next|weekend|rest)\b)[a-z][a-z ]{1,40})"
)
_WHEN_AND_WHERE = rf"(?: (?:{_DAY}|{_THERE}))*"
_WEATHER = tuple(
    re.compile(pattern + _WHEN_AND_WHERE)
    for pattern in (
        r"(?:(?:what s|what is|how s|how is|tell me|show me|check|give me|get)(?: me)? )?(?:the |a )?(?:weather|"
        r"forecast)"
        r"(?: forecast| report)?(?: (?:like|going to be(?: like)?|looking(?: like)?|look like))?",
        r"what (?:will|is|s) the weather (?:be|going to be|gonna be)(?: like)?",
        r"what s it (?:like|gonna be like|going to be like) (?:outside|out)",
        r"(?:what s |what is |what will be )?(?:the )?temperature(?= (?:outside|out|in [a-z]+$|today|tomorrow|tonight|"
        r"on ))",
        r"what s the temperature",
        r"(?:(?:c est|ca va etre) )?(?:quoi )?(?:quel |le )temps (?=(?:de )?demain|ce |a [a-z]|aujourd hui|lundi|"
        r"mardi|mercredi|"
        r"jeudi|vendredi|samedi|dimanche)(?:de )?(?:demain|aujourd hui)?",
        r"(?:is|will) it (?:be |gonna be |going to be |gonna |going to )?(?:cold|hot|warm|sunny|rainy|raining|rain|"
        r"snow|"
        r"snowing|windy|cloudy|freezing|nice|foggy|stormy|humid)",
        r"is it going to (?:rain|snow|be (?:cold|hot|warm|sunny|windy|nice))",
        r"how (?:cold|hot|warm|windy) (?:is it|will it be|is it going to be)",
        r"(?:do|will|should) i (?:need|take|bring|wear) (?:an? |my )?(?:umbrella|coat|jacket|raincoat|sunscreen|scarf)",
        r"(?:(?:quel|quelle)(?: est)? (?:le )?)temps (?:fait il|il fait|fera t il|il fera|va t il faire|il va faire|"
        r"on a|"
        r"on aura)",
        r"(?:(?:quelle est|c est quoi|donne moi|dis moi|montre moi|affiche|regarde|et) )?(?:la )?meteo",
        r"(?:il fait|il fera|fait il|va faire|il va faire) (?:combien|froid|chaud|beau|bon|moche|quel temps)"
        r"(?: comme temperature)?",
        r"(?:est ce qu il |il |va t il |est ce que ca )?(?:va )?(?:pleuvoir|neiger|pleut|neige)(?: t il)?",
        r"(?:quelle temperature|combien) (?:fait il|il fait|fera t il|il fera)",
        r"(?:j ai |est ce que j ai |ai je )?besoin (?:d un |d une |de mon )(?:parapluie|manteau|veste)",
    )
)

_MUSIC = (
    r"(?:musi(?:c|que)|songs?|chansons?|album|playlist|radio|soundtrack|jazz|rock|pop|rap|hip hop|blues|reggae|soul|"
    r"funk|techno|house(?= music)|disco|metal|punk|classical|classique|piano|lofi|lo fi|beats|ambient|opera|country|"
    r"folk|indie|"
    r"electro|r&b|salsa|zouk|kpop|k pop|variete|noel|christmas|by|instrumental|acoustic|white noise|bruit blanc|"
    r"podcasts?|morceaux?|titres? de|tubes|rain sounds?|ocean sounds?|sounds? of (?:rain|the sea|nature)|"
    r"bruits? de (?:pluie|la mer))"
)
_PLAY = re.compile(
    r"(?:(?:play|start playing|(?:i (?:want|d like|would like|wanna|feel like)|let s) (?:to )?(?:listen(?:ing)? to|"
    r"hear)|"
    r"joue(?:r|s)?|fais(?: moi| nous) ecouter|(?:je (?:veux|voudrais)|j (?:aimerais|ai envie d)|on peut) ecouter|"
    r"(?P<weak>put on|mets|met|mettre|passe|lance|start|envoie))(?: moi| nous| me| us)?) "
    r"(?:some |a bit of |a little |something (?:by )?(?!on |in |from |with |else|new|different|other)|"
    r"(?:quelque chose|un truc) (?:de |d )?(?!sur |autre|dans |avec )|"
    r"a |an |the (?=album|song|playlist|soundtrack|track)|un peu de |du |de la |de l |des |"
    r"une |un |le (?=morceau|titre|dernier album)|la (?=chanson|playlist)|l (?=album))?"
    rf"(?P<q>.+?)(?: (?:on|sur|from|with|avec) {_SITE})?(?: la)?"
)
# The name ends with its musical word: "the christmas lights" and "the metal lid" are put on too.
_PUT_IT_ON = re.compile(
    rf"^put ((?:\w+ ){{0,3}}?(?!(?:christmas|noel|metal|country|house|by) on\b){_MUSIC}"
    r"(?: (?:songs?|music|playlist|album|radio|station|tracks?|hits|tunes|classics|mix)|(?<= by)(?: \w+){1,3})?)"
    r" on(?= (?:on|from|with) |$)"
)
_NO_MUSIC = re.compile(
    r"^(?:it|this|that|these|those|them|again|back|on|off|from|with|along|something|anything|next|previous|last|first|"
    r"second|third|number|now|please|ca|le|la|les|ceci|cela|tout|suivant|encore|quelque chose|music|musique|songs?|"
    r"sound|audio|me|with me|en pause|son|volume|lecture|the (?:next|previous|last|first|second|music|song))$"
    r"|^(?:it|this|that|the (?:next|previous|last|first|second)|again|from|with|en|mon|ma|mes|my|ce|cette|cet) "
    r"|^(?:(?:the|a|le|un) )?(?:roles?|part) |^aux? |\b(?:desordre|aleatoire|random|shuffled?|pause|boucle|repeat|"
    r"loop)\b"
    r"|\b(?:mode|light|disturb|bluetooth|wi ?fi|google|"
    r"games?|jeux?|videos?|recordings?|movies?|films?|clips?|trailers?|episodes?|files?|sound|son|button|"
    r"slideshow|presentation|message|voicemail|memos?|voice notes?|notes? vocales?|chess|cards|solitaire|"
    r"enregistrement|diaporama|fichier|minuteur|timer|"
    r"alarm|alarme|window|fenetre|volume|questions|jokes?|blagues?|sourdine|le plus fort|moins fort|"
    r"(?<!radio )(?<!channel )(?<!number )(?<!hits )one$|"
    r"news|headlines|infos|informations|actualites?|actus?)\b"
)
_SOOTHING = re.compile(
    r"\b(?:rain|ocean|sea|nature|forest|waves?|thunder|sleep|relaxing|pluie|mer|vagues?|relaxants?) sounds?$"
)

# What comes before the name of the music, in any sentence that asks for it.
_LISTEN = re.compile(
    r"(?:(?:\w+ ){0,7}?(?:play|hear|listen(?:ing)? to|put on|tune(?: in)?(?: to)?|stream|turn on|start|fancy|"
    r"in the mood for|feel like(?: hearing)?|find|get|open|run|"
    r"joue[rz]?|ecoute[rz]?|fai(?:s|tes)(?= (?:du|de la|des) )|entendre|mets|mettre|mettez|lance[rz]?|passe[rz]?|"
    r"allume[rz]?|demarre[rz]?|"
    r"envie d[eu]?|"
    r"ouvre)(?: me| us| moi| nous)?) "
    r"(?:(?:hear|listen(?:ing)? to|ecouter|entendre|some|something by|a (?:little )?bit of|a little|the|a|an|"
    r"du|de la|de l|des|de|d|un peu d[eu]?|un|une|l[ae]?|les)"
    r" )*"
)
# Music without a verb: "some soft jazz please", but not "the album cover".
_ONLY_MUSIC = re.compile(
    rf"(?!(?:the|this|that|le|la|les|ce|cette|it|i|je|c|ca|what|who|is|was|qui|quel\w*|no|not|"
    rf"pas) )(?:\w+ ){{0,4}}{_MUSIC}"
    r"(?: (?:by|de|du|d|par|for|pour) \w+(?: \w+){0,3})?(?: (?:now|maintenant|today|tonight))?"
)
_ON_A_SITE = re.compile(rf" (?:on|sur|from|with|avec) {_SITE}$")
_PLAYING = re.compile(r" (?:playing|going|for (?:me|us)|now|right now|maintenant|pour (?:moi|nous))$")
_NOT_A_NAME = re.compile(
    r"^(?:and|et|but|mais|or|ou|to|that|which|because|button|bouton)\b|\b(?:playlist|favou?rites|favoris|liked|library|"
    r"bibliotheque|pictures?|photos?|images?)\b"
)
# "How tall is it? Look it up", and a request that somebody else should carry out.
# "Quelle est" and "qu'elle est" sound the same, so the recognizer writes either of them.
_HEARD_WRONGLY = re.compile(r"^\W*qu['\u2019] ?elle(s?) (?=(?:est|sont)\b)", re.IGNORECASE)
_LOOK_IT_UP = re.compile(
    r"\b(?:look|google|check|find) (?:it|that|them) (?:up|out)\b|\b(?:mail|e ?mail|send|text|read|tell|envoie|lis|dis)"
    r"(?: |-)(?:it|them|that|la|le|les) (?:to|a|au)\b|^(?:ask|demande[rz]?|tell (?!me|us)|dis (?:a|au) )\b"
)
# "Scroll until you see the price" is no question about a price.
_SOMETHING_TO_DO = re.compile(
    r"(?:scroll|click|tap|press|type|write|draw|paint|open|close|select|choose|pick|drag|drop|move|copy|paste|delete|"
    r"remove|rename|save|send|reply|forward|print|fill|enter|go (?:back|to|down|up)|switch|turn|create|"
    r"make (?:a|an|me)|dim|"
    r"add|insert|install|uninstall|download|upload|translate|summari[sz]e|book|order|buy|call|wait|stop|"
    r"fais defiler|descends|clique|appuie|tape|ecris|dessine|ouvre|ferme|selectionne|choisis|deplace|copie|colle|"
    r"supprime|renomme|enregistre|envoie|reponds|imprime|remplis|cree|ajoute|insere|installe|telecharge|traduis|"
    r"resume|reserve|commande|achete|appelle|attends|arrete|eteins|eteindre|"
    r"(?:clique|appuye|tape|dessine|ferme|selectionne|deplace|copie|colle|supprime|renomme|enregistre|envoye|imprime|"
    r"cree|ajoute|insere|installe|telecharge|resume|reserve|commande|achete|appele|arrete|allume)[rz])\b|"
    # A post and a mailbox: "tweet that the shop is closed", "check Outlook"; but "tweet by the BBC", "post office".
    r"(?:(?:an? )?new |(?:un )?nouveau )?(?:re)?tweet\b(?! (?:by|from|of|de|du)\b)|"
    r"publi(?:sh|e[rz]?)\b|post (?:that|on|to|an?|the|this|it|about)\b|poste[rz]? (?:que|qu|sur|une?|la|le|ce)\b|"
    r"(?:check|read|look at|regarde[rz]?|verifie[rz]?|consulte[rz]?|lis) "
    r"(?:outlook|gmail|thunderbird|whats ?app|messenger|teams|slack|discord|instagram|facebook|twitter|linkedin)"
    r"(?:$| (?:for|and|pour|et)\b)"
)

_OWN_OR_HERE = re.compile(
    # "the new address for Bill that I added on Friday"
    r"\b(?:that|which|what) (?:i|we) (?:just )?(?:added|got|sent|wrote|saved|made|took|copied|received|put|had)\b|"
    r"\b(?:que|qu) (?:j ai|on a|nous avons) \w+|"
    r"(?<!for )(?<!pour )\b(?:my|mes|mon|ma|our|notre|nos)\b|\b(?:(?:this|that|the|current) (?:page|document|file|"
    r"folder|e ?mail|site|text|list|"
    r"sheet|chat|conversation|window|app|menu)|(?:ce|cette|cet|la|le) (?:page|document|fichier|dossier|texte|feuille)|"
    r"here|ici|contacts|the word|le mot|button|bouton|lien|link)\b(?! d ici)"
)
_ONLY_A_POINTER = re.compile(
    r"(?:(?:it|this|that|them|these|those)(?: up)?|ca|cela|ceci|something|quelque chose|up|for|sur|on)"
)
# "... and tell me what you find" is a second job, and the search is only the first half of the request.
_AND_MORE = re.compile(
    r"\b(?:and|et|then|puis)(?: then| puis| ensuite)? (?:tell|read|write|note|put|save|copy|paste|send|e ?mail|text|"
    r"open|click|"
    r"play|show|give|add|make|create|download|print|translate|summari[sz]e|compare|pick|choose|select|buy|order|book|"
    r"start|"
    r"close|dis|lis|ecris|note|mets|enregistre|copie|colle|envoie|ouvre|clique|joue|montre|donne|ajoute|fais|cree|"
    r"telecharge|"
    r"imprime|traduis|resume|choisis|achete|lance|ferme)\b"
)
_FILE_NAME = re.compile(r"\w\.[A-Za-z]\w{1,3}\b")
_ARTICLE = re.compile(r"^(?:an?|some|un|une|des|du|de la|de l) ")


@dataclass(frozen=True)
class Lookup:
    """A request for the web."""

    kind: Kind
    # The name of the site; empty if music was asked for without saying where.
    site: str
    # The owner's words, all that the site sees of the request.
    about: str
    url: str
    french: bool = False
    # Where the way leads to, for "directions"; ``about`` also has the start.
    place: str = ""

    def on(self, site: str) -> Lookup:
        """Return the same request for another site, such as "Spotify" for music without a place."""
        return replace(self, site=site, url=_address(site, self.french, "") + quote(self.about, safe=""))


@functools.cache
def country() -> str:
    """Return the two letters of the country that Windows is set to, or nothing if it does not say."""
    buffer = ctypes.create_unicode_buffer(16)
    try:
        length = ctypes.windll.kernel32.GetUserDefaultGeoName(buffer, len(buffer))
    except (AttributeError, OSError):
        log.info("Windows does not say which country it is set to")
        return ""
    return buffer.value if length and re.fullmatch(r"[A-Z]{2}", buffer.value) else ""


def wanted(text: str, is_app: Callable[[str], object], *, country: str = "") -> Lookup | None:
    """Return what ``text`` wants from the web, or ``None`` if it wants something else.

    Args:
        text: What was said.
        is_app: Tells whether a name is that of an installed program, which "play chess" is about.
        country: The two letters of the country whose shops are meant.
    """

    def understand(request: str) -> Lookup | None:
        return _understand(request, is_app, country)

    text = _HEARD_WRONGLY.sub(r"quelle\1 ", text)
    if found := understand(text):
        return found
    found = asides.core(text, understand)
    # "The fan is going mental, what is hogging the processor" asks about this computer, whatever is left of it.
    here = questions.is_about_this_computer(fold(text)) or questions.sounds_private(text)
    return None if found and found.kind == "facts" and here else found


def of_kind(kind: str, text: str) -> Lookup | None:
    """Return the page for ``text``, of which only the kind is known; ``None`` if it is no plain question.

    The words are searched for as they were said. Whatever points at this computer, starts with something to do there
    or has a second task in it is turned down, whoever says that it is for the web.

    Args:
        kind: "play", or what the answer is about, as :mod:`openskydive.gist` names it.
        text: What was said.
    """
    said = asides.bare(text).replace(",", "")
    if (
        not 1 < len(said.split()) <= MAX_ABOUT_WORDS + 8
        or _AND_MORE.search(said)
        or _LOOK_IT_UP.search(said)
        or _FILE_NAME.search(text)
        or questions.about_their_time(text)
        or questions.points_here(text)
        and not (kind == "weather" and questions.about_the_weather(text))
    ):
        return None
    french = is_french(fold(text))
    if kind == "play":
        return _named_music(said, text, french)
    if _SOMETHING_TO_DO.match(said):
        return None
    return _read("weather" if kind == "weather" else "facts", "Google", as_said(text, said), french)


def is_something_to_do(said: str) -> bool:
    """Return whether ``said``, folded, starts with something to do on a computer: "open Spotify", "call Paul"."""
    return _SOMETHING_TO_DO.match(said) is not None


def _named_music(said: str, text: str, french: bool) -> Lookup | None:
    """Return what to play in a sentence that names it somewhere: "I'm in the mood for some Nina Simone"."""
    found = _LISTEN.match(said)
    if found is None and not _ONLY_MUSIC.fullmatch(_ON_A_SITE.sub("", said)):
        return None
    words = _PLAYING.sub("", _ON_A_SITE.sub("", said[found.end() if found else 0 :]))
    if not words or _NO_MUSIC.search(words) or _NOT_A_NAME.search(words):
        return None
    if questions.stands_for_something_here(words):
        return None
    if len(words.split()) > MAX_ABOUT_WORDS:
        return None
    where = _ON_A_SITE.search(said)
    site, about = _site(where) if where else "", as_said(text, words)
    if site and site not in _MUSIC_SITES:
        return None
    return Lookup("play", site, about, _address(site or "YouTube", french, "") + quote(about, safe=""), french)


def _understand(text: str, is_app: Callable[[str], object], country: str) -> Lookup | None:
    said = asides.bare(text).replace(",", "")
    if not said or len(said.split()) > MAX_ABOUT_WORDS + 8:
        return None
    if _AND_MORE.search(re.sub(r"\b(?:copy|cut) and paste\b", "", said)):
        return None
    french = is_french(fold(text)) or bool(re.search(r"\b(?:cherche|recherche|trouve|joue|mets|meteo)\b", said))
    for pattern in _WEATHER:
        if pattern.fullmatch(said):
            # The question itself is the best search: the site knows where the computer is, and which day is meant.
            return _read("weather", "Google", as_said(text, said), french)
    if topic := questions.about_the_news(said):
        return _read("facts", "Google News", as_said(text, topic), french)
    return (
        _way(said, text, french)
        or _near(said, text, french)
        or _search(said, text, french, country)
        or _video(said, text, french)
        or _music(said, text, french, is_app)
        or _fact(said, text, french)
    )


def _fact(said: str, text: str, french: bool) -> Lookup | None:
    """Return a question about the world; "what is main.py" is about a file."""
    if _FILE_NAME.search(text) or not questions.about_the_world(said):
        return None
    return _read("facts", "Google", as_said(text, said), french)


def _read(kind: Kind, site: str, about: str, french: bool) -> Lookup:
    """Return a request whose answer is read from the page, not only shown."""
    return Lookup(kind, site, about, _address(site, french, "") + quote(about, safe=""), french)


def _video(said: str, text: str, french: bool) -> Lookup | None:
    """Return the video to play; "play the video" without more is about the one in front."""
    found = _PLAY_A_VIDEO.fullmatch(said)
    about = _about(found["q"], text) if found else ""
    if not about:
        return None
    return Lookup("play", "YouTube", about, _address("YouTube", french, "") + quote(about, safe=""), french)


def _address(site: str, french: bool, country: str) -> str:
    english, french_one = next((one, other) for name, one, other in _SITES.values() if name == site)
    address = french_one if french and french_one else english
    return address.replace("{shop}", _SHOPS.get(country, "com")).replace("{auction}", _AUCTIONS.get(country, "com"))


def _site(found: re.Match[str]) -> str:
    """Return the name of the site that a match names."""
    named = found.groupdict()
    if named.get("web"):
        return "Google"
    said = named.get("site")
    return next((name for words, (name, _, _) in _SITES.items() if said and re.fullmatch(words, said)), "")


def _about(words: str, text: str) -> str:
    """Return the words to search for as they were said, or nothing if they are about something on this computer."""
    words = _ARTICLE.sub("", words.strip())
    # "Look up from your work" is no search either.
    if (
        not words
        or _ONLY_A_POINTER.fullmatch(words)
        or _OWN_OR_HERE.search(words)
        or questions.stands_for_something_here(words)
        or re.match(r"(?:from|at|to|into) ", words)
    ):
        return ""
    return as_said(text, words) if len(words.split()) <= MAX_ABOUT_WORDS else ""


def _search(said: str, text: str, french: bool, country: str) -> Lookup | None:
    site, query = "", ""
    if (
        (found := _THERE_AND_LOOK.fullmatch(said))
        or (found := _ON_THE_SITE.fullmatch(said))
        and (found["site"] or found["link"])
        or (found := _THIS_ON_THE_SITE.fullmatch(said))
    ):
        site, query = _site(found), found["q"]
    elif found := _PICTURES.fullmatch(said):
        if _THEIR_PEOPLE.search(said):
            return None  # "photos of the kids" are the owner's own
        site, query = "Google Images", found["q"]
    elif (found := _ONLINE.fullmatch(said)) or (found := _GOOGLE_IT.fullmatch(said)):
        site, query = "Google", found["q"].removesuffix(" online").removesuffix(" up")
    elif found := re.fullmatch(r"look (?P<q>.+) up", said):
        site, query = "Google", found["q"]
    elif found := _KNOWN_ON.fullmatch(said):
        site, query = "Wikipedia", found["q"]
    elif found := _FIND_A_VIDEO.fullmatch(said):
        site, query = "YouTube", found["q"] or found["q2"]
    elif found := _WEB_THINGS.fullmatch(said):
        site, query = "Google", found["q"]
    about = _about(query, text)
    if not site or not about:
        return None
    return Lookup("results", site, about, _address(site, french, country) + quote(about, safe=""), french)


def _near(said: str, text: str, french: bool) -> Lookup | None:
    found = _NEAREST.fullmatch(said)
    about = as_said(text, found["q1"] or found["q2"]) if found else ""
    if found is None or not about or _SOMETHING_TO_DO.match(said):
        return None
    if _ON_THE_SCREEN.search(said) or _NO_BUSINESS.search(said):
        return None
    return Lookup("results", "Google Maps", about, _address("Google Maps", french, "") + quote(about, safe=""), french)


def _way(said: str, text: str, french: bool) -> Lookup | None:
    """Return the way to a place on the map; ``None`` for "how do I get to the settings"."""
    how = ""
    for mode, words in _HOW.items():
        shorter = re.sub(rf" (?:{words})\b", "", said)
        if shorter != said:
            said, how = shorter, mode
            break
    for pattern in _DIRECTIONS:
        found = pattern.fullmatch(said)
        if found is None or _ON_THE_SCREEN.search(found["to"]) or _NO_PLACE.fullmatch(found["to"]):
            continue
        # "The best way to remove a stain" goes nowhere; a place has an article or a name of its own.
        if (
            "way to " in said
            and not re.match(r"(?:the|a|an|my) ", found["to"])
            and as_said(text, found["to"])[:1].islower()
        ):
            continue
        named = found.groupdict()
        ends = [end for end in (found["to"], named.get("start")) if end]
        if any(
            _THEIR_PLACE.search(end) or _THEIR_PEOPLE.search(end) or questions.stands_for_something_here(end)
            for end in ends
        ):
            return None
        to, start = as_said(text, found["to"]), as_said(text, named.get("start") or "")
        how = how or ("driving" if named.get("drive") else "walking" if named.get("walk") else "")
        query = {"api": "1", "destination": to} | ({"origin": start} if start else {})
        query |= {"travelmode": how} if how else {}
        url = f"https://www.google.com/maps/dir/?{urlencode(query)}"
        return Lookup("directions", "Google Maps", f"{to} {start}".strip(), url, french, to)
    return None


def _music(said: str, text: str, french: bool, is_app: Callable[[str], object]) -> Lookup | None:
    # "Put classic rock on" is "put on classic rock"; the kettle and a border are put on too.
    said = _PUT_IT_ON.sub(r"put on \1", said)
    found = _PLAY.fullmatch(said)
    if found is None:
        return None
    site, words = _site(found), found["q"]
    if site and site not in _MUSIC_SITES:
        return None
    on_video = site and re.search(r"\b(?:videos?|clips?|trailers?|episodes?)\b", words) and not found["weak"]
    if _NO_MUSIC.search(words) and not on_video and not _SOOTHING.search(words):
        return None
    about = as_said(text, words)
    if found["weak"] and not re.search(rf"\b{_MUSIC}\b", words) and not _is_name(about, found, bool(site)):
        return None
    if is_app(about) or is_app(words) or len(words.split()) > MAX_ABOUT_WORDS:
        return None
    if questions.stands_for_something_here(words):
        return None
    return Lookup("play", site, about, _address(site or "YouTube", french, "") + quote(about, safe=""), french)


def _is_name(about: str, found: re.Match[str], on_a_site: bool) -> bool:
    """Return whether "put on ..." names an artist: "Billie Eilish", but not "put on the kettle" or "lance Excel"."""
    if not all(word[:1].isupper() for word in about.split()):
        return False
    verb = found["weak"]
    if verb in {"lance", "start", "envoie"}:
        return on_a_site
    # One word alone may be anything; "du Brassens" and "some Mozart" are music.
    return len(about.split()) > 1 or bool(re.search(r"\b(?:some|du|de l|de la) $", found.string[: found.start("q")]))

"""Tells questions about the world, "how tall is Mount Everest?", from those about this computer, without a model.

:func:`about_the_world` is strict, because its answer decides whether the words may be typed into a search page: a
question with "my", "this" or "you" in it, or about a window, a file, a mail or a meeting, stays on the computer. So
does a bare "what is the total?", which is about something on the screen, and "what is on the list?" or "what is Tara's
number?", which only the owner's own things can answer. A question that is turned down here is not lost; the planner
looks at the screen for it as before.

:func:`points_here`, :func:`about_their_time` and :func:`sounds_private` are the parts of it that also bind the decision
model (see :mod:`openskydive.gist`). :func:`stands_for_something_here` binds what the owner tells the app to search for:
"the name on the invoice" is a search that only somebody who sees the invoice can make.
"""

from __future__ import annotations

import re

from openskydive.when import fold

# What people say in front of a question, and "est-ce que" inside it.
_INTRO = re.compile(
    r"^(?:(?:tell me|(?:do|can) you (?:know|tell me)|do you happen to know|i wonder|i (?:want|d like) to know|look up|"
    r"find out|dis moi|(?:est ce que )?tu (?:sais|peux me dire)|sais tu|je me demande|je (?:veux|voudrais) savoir|and|"
    r"et|so|"
    r"alors) )+"
)
_LANGUAGE = (
    r"(?:english|french|spanish|italian|german|portuguese|dutch|swedish|norwegian|danish|finnish|polish|czech|greek|"
    r"turkish|russian|ukrainian|arabic|hebrew|hindi|chinese|mandarin|cantonese|japanese|korean|thai|vietnamese|malay|"
    r"indonesian|tagalog|latin|welsh|irish|anglais|francais|espagnol|italien|allemand|portugais|neerlandais|suedois|"
    r"norvegien|danois|finnois|polonais|tcheque|grec|turc|russe|ukrainien|arabe|hebreu|chinois|japonais|coreen|"
    r"vietnamien|malais|indonesien|breton|corse)"
)
# A question of a fixed form about a word or a clock elsewhere: nothing in it can point at the screen but a pronoun.
_ABOUT_A_WORD = tuple(
    re.compile(pattern)
    for pattern in (
        rf"how (?:do|would|can) (?:you|i|we) say (?P<q>.+) in {_LANGUAGE}",
        r"how (?:do|would) (?:you|i|we) (?:spell|pronounce) (?P<q>.+)",
        rf"translate (?P<q>.+) (?:in|into|to) {_LANGUAGE}",
        r"what does (?:the word )?(?P<q>.+) mean(?: in [a-z]+)?",
        r"(?:define|(?:what s |what is )?(?:the )?(?:definition|meaning) of|another word for|(?:a |find (?:me )?a )?"
        r"synonyms? (?:of|for)) (?P<q>.+)",
        r"what does (?P<q>[a-z0-9]+) stand for",
        r"what time is it (?:right now |now )?in (?P<q>.+)",
        r"what (?:language|languages) do (?:they|people|you) speak in (?P<q>.+)",
        r"how long (?:does it take|do (?:i|you)|should (?:i|you)|would it take) (?:to )?(?P<q>(?!get to|go to).+)",
        r"is it (?:safe|ok|okay|healthy|bad|good|legal|normal|possible|dangerous) to (?P<q>.+)",
        r"what(?: s| is) the (?:best|fastest|easiest|right|cheapest) way to (?P<q>.+)",
        r"(?:how (?:do|can|should) (?:i|you|we)|how to|comment(?: (?:je|on|tu) (?:fais|fait) pour|"
        r" faire pour)?) (?P<q>(?:cook|bake|boil|"
        r"fry|roast|poach|grill|steam|clean|get rid of|tie|knit|grow|peel|wash|iron|sharpen|treat|cure|heal|fix a|"
        r"make|remove|"
        r"cuire|cuisiner|nettoyer|enlever|se debarrasser|nouer|tricoter|cultiver|eplucher|laver|repasser|soigner|"
        r"faire|preparer) .+)",
        rf"comment (?:on dit|dit on|dire|tu dis) (?P<q>.+) en {_LANGUAGE}",
        r"comment (?:(?:ca )?s ecrit|on ecrit|ecrit on|se prononce|(?:ca )?se prononce) (?P<q>.+)",
        rf"(?:traduis|traduire|traduit)(?: moi)? (?P<q>.+) en {_LANGUAGE}",
        r"(?:(?:ca|que) veut dire(?: quoi)?|qu est ce que (?:ca )?veut dire|que signifie|qu est ce que signifie|"
        r"(?:(?:c est quoi|quelle est|donnez?(?: moi)?|trouvez?(?: moi)?|cherche[rz]?) )?(?:la )?definition d[eu]?) "
        r"(?P<q>.+)",
        # "Définir" is also "to set": a volume, an alarm, a margin.
        r"defini(?:s|r|t|ssez)(?: moi)? (?P<q>(?!(?:(?:un|une|le|la|l|les|mon|ma|mes|des) )?(?:volume|son|luminosite|"
        r"fond|mode|heure|date|langue|police|couleur|taille|marges?|zone|style|theme|niveau|valeur|largeur|hauteur|"
        r"limite|objectif|nom|titre|format|page|priorite|prix|echeance|delai|temperature)\b)\S+(?: \S+){0,3})",
        r"(?:(?:trouve|donne|cherche)(?: moi)? )?(?:un |des )?synonymes? (?:de|d|du|pour) (?P<q>.+)",
        r"(?:il est )?quelle heure (?:est il|il est) (?:a|au|en|aux) (?P<q>.+)",
    )
)
_ASKS = re.compile(
    r"(?:"
    r"who (?:is|was|are|were|s|did|does|has|won|[a-z]+(?:ed|nted)|wrote|made|built|sang|sings|said|found|led|leads|"
    r"ran|runs|"
    r"owns|became|began|drew|holds|broke|stole|shot|killed|plays|played)|"
    r"what (?:is|s|are|was|were|do|does|did|year|temperature|country|city|language|kind|type|colou?r|causes?|happened|"
    r"happens)|"
    r"which (?:country|city|year|planet|team|animal|language|river|king|queen|president|actor|film|movie|book|state)|"
    r"when (?:is|was|did|does|do|are|were|will)|where (?:was|were|did|do|does)|why (?:is|are|do|does|did|was|were|"
    r"can t)|"
    r"how (?:tall|high|big|large|old|many|much|deep|fast|heavy|hot|cold|wide|common|dangerous|far (?:is|away)|long "
    r"(?:is|was|were|are|do|does|did)|did|(?:is|are|was|were) [a-z ]+ (?:made|built|formed))|"
    r"(?:is|are|was|were|can|do|does) (?:an?|humans|people|cats|dogs|all) [a-z]+|"
    r"qui (?:est|a|etait|sont|ont|avait|etaient|fut)|(?:a |en |de |dans )?quel(?:le)?s?|"
    r"qui (?:chante|joue|dirige|possede|gagne)|c est qui|c etait qui|(?:c est |c etait )?quand(?: est ce que)?|"
    r"pourquoi(?: est ce que)?|(?:c est |ca fait |il y a |ca coute )?combien|c est quoi|c etait quoi|qu est ce qu(?:e|"
    r"i|un|une)?|"
    r"ou (?:est ne|est nee|se trouve|est situee?|a eu lieu|est mort|est morte)|"
    r"comment (?:s appel(?:le|ait)|est (?:mort|morte|ne|nee|fait|faite)|on fabrique|se fabrique|fonctionne)"
    r") (?P<q>.+)"
)

# Words that point at somebody, or at what was said before or is in front.
_WHO_OR_WHICH = (
    r"i|m|my|mine|me|we|us|our|you|your|yours|here|they|them|he|she|his|her|je|j|mon|ma|mes|moi|nous|notre|nos|tu|toi|"
    r"ton|ta|tes|vous|votre|vos|lui|leur"
)
# Words for this computer and what is on it.
_WHAT_IS_HERE = (
    r"this|that|these|those|it|its|ca|ce|cet|cette|ces|ceci|cela|ici|"
    r"screen|windows?|tabs?|pages?|buttons?|icons?|menus?|dialogs?|cursor|selected|selection|highlighted|clipboard|"
    r"files?|folders?|documents?|paragraphs?|sentence|cells?|columns?|rows?|sheets?|slides?|spreadsheet|attachments?|"
    r"links?|passwords?|pin|phone number|e ?mails?|mails?|messages?|inbox|unread|chats?|conversation|notifications?|"
    r"meetings?|appointments?|calendar|deadline|contract|invoices?|report|budget|contacts?|"
    r"apps?|applications?|programs?|computer|laptop|pc|desktop|disk|disc|(?:hard|usb|flash|the|[a-z]) drive|memory|"
    r"ram|cpu|gpu|battery|wi ?fi|"
    r"bluetooth|network|ip|printer|microphone|speakers?|downloads?|updates?|install(?:ed)?|settings?|errors?|warning|"
    r"timers?|alarms?|reminders?|stopwatch|tasks?|to ?do|build|status|progress|question|option|item|"
    r"websites?|site|trash|recycle bin|audio|processor|processeur|fan|startup|macros?|routines?|agents?|tests?|repo|"
    r"branch|commit|server|picture|video|recording|"
    r"dentist|dentiste|backups?|sauvegardes?|router|routeur|box|internet|"
    r"letters?|account|savings|plan|table|text|font|word|cop(?:y|ies)|macro|key|print|bold|lettres?|compte|banque|"
    r"tableau|"
    r"corbeille|demarrage|serveur|branche|texte|image|"
    r"ecran|fenetres?|onglets?|boutons?|icones?|curseur|selectionnee?s?|presse papiers?|fichiers?|dossiers?|"
    r"paragraphes?|phrase|cellules?|colonnes?|lignes?|feuilles?|diapos?|tableur|pieces? jointes?|liens?|mots? de passe|"
    r"numero|courriels?|reunions?|rendez vous|agenda|calendrier|contrat|factures?|rapport|contacts?|applis?|logiciels?|"
    r"programmes?|ordinateur|ordi|bureau|disque|memoire|batterie|reseau|imprimante|micro|enceintes?|telechargements?|"
    r"mises? a jour|parametres?|reglages?|erreurs?|minuteurs?|alarmes?|reveils?|rappels?|liste de taches|statut"
)
_THIS = r"this|that|these|those|it|its|ca|ce|cet|cette|ces|ceci|cela|ici|"
_POINTS_HERE = re.compile(rf"\b(?:{_WHO_OR_WHICH}|{_WHAT_IS_HERE})\b")
_ON_THIS_COMPUTER = re.compile(rf"\b(?:{_WHAT_IS_HERE})\b")
_WEATHER_WORD = re.compile(
    r"\b(?:weather|forecasts?|temperatures?|degrees|climate|umbrella|coat|jacket|raincoat|sunscreen|sunglasses|scarf|"
    r"gloves|boots|(?:rain|snow|sun|wind|storm|cloud|fog|ice|hail|humid|thunder)\w*|cold|hot|warm(?:er)?|chilly|"
    r"freezing|cool(?:er)?|wet|dry|outside|hurricanes?|tornado\w*|heat ?wave|"
    r"meteo\w*|temps|climat|degres|parapluie|manteau|veste|echarpe|gants|bottes|pluie|pleu\w+|neig\w+|soleil|"
    r"ensoleille\w*|vent|orages?|orageux|nuag\w+|brouillard|verglas|grele|humide|froid|chaud|frais|dehors|"
    r"ouragan|canicule|gel|gele|solaire)\b"
)
_HEAT_IN_HERE = re.compile(
    rf"\b(?:{_WHAT_IS_HERE.removeprefix(_THIS)}|(?:graphics|video) card|carte graphique|fridge|frigo|freezer|"
    r"congelateur|oven|four|heating|chauffage)\b"
)
_TO_TRANSLATE_HERE = re.compile(
    rf"(?:this|that|it|these|ce|cet|cette|ces|ca)\b.*|(?:the|my|le|la|les|mon|ma|mes) (?:{_WHAT_IS_HERE})\b.*"
)
# Words that point at the owner's things or at what is in front, also where "you" and "I" are only a way to ask:
# "how do you pronounce quinoa".
_POINTER = re.compile(
    rf"\b(?:{_WHAT_IS_HERE.removeprefix(_THIS)}|"
    r"this|these|those|ceci|cela|ici|my|mine|our|ours|your|yours|his|her|hers|their|theirs|he|she|him|them|"
    r"mon|ma|mes|notre|nos|ton|ta|tes|votre|vos|ses|leurs?|elle|lui|eux)\b"
    r"|\b(?:ce|cet|cette|ces) (?!(?:soir|matin|midi|week|apres|moment|mois|an|annee|semaine|que|qu|qui)\b)"
    r"|\bthat (?:\w+$|one|again|page|word|guy|man|woman|person|song|place)"
    r"|\b(?:is|was|does|did|do|of|about|for|with|to) it$"
    r"|\b(?:did|have|had) (?:i|we)\b|\b(?:ai je|avons nous)\b"
    r"|\b(?:i|we) (?:just|already|named?|typed|wrote|copied|said|told|went|had|saw)\b"
    r"|\b(?:je|j|on|nous) (?:viens|venons|vient|ai|a|avons)\b (?:de\b|copie|ecrit|dit|vu|note)"
)
# The same words where they point at nobody: "this week", "in my area", "news updates", "when he died", "écran solaire".
_NO_POINTER = re.compile(
    r"\b(?:this (?:weeks?|months?|mornings?|afternoons?|evenings?|years?|week ?ends?|season|summer|winter|spring|"
    r"autumn|"
    r"fall|century|coming|past|last|next|(?:mon|tues|wednes|thurs|fri|satur|sun)day)|these days|"
    r"(?:this|my|our) (?:local |current |exact |own )?(?:area|region|city|town|home ?town|village|neighbou?rhood|"
    r"location|"
    r"position|country|state|province|county|time ?zone|zip code|post ?code|part of the \w+)|"
    r"(?:my|an|the|mon|un) (?:umbrella|parapluie)|my (?:coat|jacket|sunscreen|sunglasses|raincoat|scarf|gloves)|"
    r"(?:(?:news|weather|traffic|sports?|scores?|stocks?|market|live) )+(?:updates?|reports?|status)|"
    r"updates? (?:on|about|of|from|regarding|concerning)|"
    r"(?:status|statut|etat) (?:of|de) (?:the |la )?(?:current )?(?:weather|meteo|traffic|roads?|flights?)|"
    r"word (?!documents?\b|files?\b|docs?\b|that\b|i\b|in\b|on\b|app\b)(?=\w)|(?:computer|video) games?|"
    r"(?:front|home|wikipedia|web) pages? (?:of|on|about)|audio ?books?|(?:tv|radio|talk) programs?|programs? about|"
    r"(?:when|before|after|until) (?:he|she|they) (?:died|was|were|became|won|retired|started|got|left office)|"
    r"(?:in|during|of) (?:his|her|their|its) (?:career|life|lifetime|history|prime)|"
    r"ce (?:soir|matin|midi|week ?end|mois|jour|moment|siecle|samedi|dimanche|lundi|mardi|mercredi|jeudi|vendredi)|"
    r"cet (?:apres midi|ete|hiver|automne)|cette (?:semaine|annee|nuit|saison|apres midi|region|ville)|"
    r"ces (?:jours ci|jours|derniers (?:temps|jours|mois)|dernieres (?:semaines|heures))|"
    r"(?:ma|mon|notre|mes) (?:ville|region|quartier|pays|secteur|position|emplacement|localisation|coin|village|zone|"
    r"departement|code postal|fuseau horaire|manteau|veste|echarpe|lunettes de soleil)|"
    r"\w+ t elles? (?=\w)|(?<!ou )(?:est|sera|sont|seront|etait) elles? (?=\w)|"
    r"mises? a jour (?:sur|concernant|meteo|politiques?|(?:de|des|du) (?:l )?(?:news|nouvelles|infos|actualites?|"
    r"elections?|score|match|marche))|(?:nouvelles|dernieres) mises? a jour|(?:rapport|bulletin) (?:meteo|sur)|"
    r"par rapport a|font partie|livres? audio|jeux? (?:d ordinateur|video)|ecran solaire|micro ondes?|"
    r"bureaux? de (?:tabac|poste|change|vote)|premiere page (?:de|du|des))\b|^he (?=quel|a |est|ou |comment|combien)"
)
# "Am I free on Friday", "who am I meeting after lunch", "quand vois-je Paul": no word points at the owner's calendar,
# and still nobody else can answer. "When will we see the next eclipse" is for everybody.
_A_TIME = (
    r"(?:$|(?:today|tonight|tomorrow|later|now|this|next|at|on|after|before|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)days?|"
    r"aujourd|demain|ce|cet|cette|apres|avant|a|la semaine|le (?:matin|soir|midi|week|\d+|premier)|"
    r"(?:le )?(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche))\b)"
)
_THEIR_TIME = re.compile(
    r"\b(?:am i|are we|i m|i am|we re|we are|will (?:i|we) be) (?:\w+ ){0,2}?"
    r"(?:free|busy|available|late|booked|off|expected|invited)\b|"
    r"\b(?:who|whom|what|when|where) (?:am i|are we|will (?:i|we) be) (?:\w+ )?"
    r"(?:seeing|meeting|doing|having|working|visiting|calling|going|flying)\b|"
    r"\bwhat (?:else )?(?:do|have|did) (?:i|we) (?:have|got)(?: got)?"
    rf"(?: (?:planned|scheduled|coming up|going on|left))* ?{_A_TIME}|"
    r"\b(?:do|did) (?:i|we) have (?:anything|something|(?:any )?plans|time)\b|"
    r"\b(?:when|where|what time) do (?:i|we) (?:(?:have|need) to (?:be|leave|work)|work|finish|leave|meet|fly)\b|"
    r"\b(?:suis je|sommes nous|serai je|serons nous|je suis|j suis|nous sommes|je serai|nous serons|on est|on sera) "
    r"(?:\w+ ){0,2}?"
    r"(?:libres?|pris|prises?|occupee?s?|disponibles?|dispos?|en retard|en conge|attendue?s?|invitee?s?)\b|"
    r"\b(?:vois|rencontre|retrouve|travaille|fais) je\b|\b(?:voyons|rencontrons|retrouvons) nous\b|"
    r"\b(?:qui|quand|que|qu|quoi)(?: est ce)?(?: (?:que|qu))? (?:je|j|on|nous) "
    r"(?:vois|voit|voyons|rencontre|rencontrons|retrouve|retrouvons|fais|fait|faisons|travaille|travaillons|ai|a|avons)"
    rf"(?: (?:de prevu|prevu|a faire))* ?{_A_TIME}|"
    r"\b(?:j ai|on a|nous avons) (?:quelque chose|un truc|du temps|le temps)\b|"
    rf"\b(?:je travaille|nous travaillons) (?:quand|{_A_TIME})"
)
# What only an invitation, a list or an address book knows. "The party" may be a political one, so the decision model
# can overrule this if it is very sure.
_PRIVATE = re.compile(
    r"\b(?:events?|part(?:y|ies)|invitations?|invited|guests?|dress code|schedule[ds]?|planned|plans|lists?|listed|"
    r"to ?dos?|errands?|chores?|groceries|jobs? to|colleagues?|friends?|neighbou?rs?|wedding|birthdays?|"
    r"evenements?|evenement|fetes?|invites?|prevue?s?|planifiee?s?|listes?|repertoriee?s?|taches?|travaux|courses|"
    r"collegues?|amie?s?|voisine?s?|mariage|anniversaires?|(?:jour|semaine|date|fiche|bulletin) de paie|"
    r"pay ?(?:days?|weeks?|checks?|slips?|roll)|vestimentaire)\b"
    # "Tara's number", "the address of Tara", "Tara's job title"
    r"|\b\w+ s (?:[a-z]+ ){0,2}(?:number|address|contact|details|information|info|house|job|place|age)\b"
    r"|\b(?:(?:phone|telephone|mobile|cell|home|contact|corporate|e ?mail) (?:number|address|info\w*|details)|"
    r"job title|(?:address|number) (?:of|for)|adresse (?:de|du|d)|titre du poste|coordonnees)\b"
    # a first name alone: "how old is Joanne", "news from Agnes"
    r"|^how old is [a-z]+(?: [a-z])?$|^quel age a [a-z]+(?: [a-z])?$|"
    r"(?:^|\b(?:any|some|the|de|des|les|have) )(?:news|nouvelles) (?:from|de) (?!(?:bbc|cnn|reuters|fox|sky|nbc|abc|"
    r"cbs|"
    r"npr|afp|bloomberg|france|europe|africa|asia|today|abroad)$)[a-z]+$"
)
# "What is the total" and "quel est le titre" are about something in front; "the capital of Peru" is not.
_BARE = re.compile(
    r"(?:(?:is|s|are|was|were|est|sont|etait|doit etre) )?(?:the|le|la|l|les) [a-z0-9]+(?: [a-z0-9]+)?|"
    r"(?:how (?:many|much)|combien(?: de)?|(?:a |en |de |dans )?quel(?:le)?s?) [a-z]+|"
    r"(?:what|when) (?:does|do|did|will) the [a-z]+ (?:end|start|begin|expire|finish|stop|say|do|show|look like)|"
    # "The address of that restaurant again" is something that was said or written before.
    r".* (?:again|already|deja)"
)
_SAID_BY_SOMEBODY = re.compile(
    r" (?:[a-z]+ )?(?:write|say|send|reply|want|answer|ask)\b.*|"
    r".* (?:ecrit|envoye|repondu|dit|veut|left|calling|there|il|la|de temps|sont passees?)|.*\breste\b.*"
)

_GOING_ON = re.compile(
    r"(?:est |sont )?(?:playing|up|new|wrong|happening|going on|next|open|running|on|off|missing|changed|different|"
    r"shown|"
    r"each|de temps|neuf|ouverte?s?|allumee?s?)\b.*"
)

# "Play me the latest business news from Reuters": how people ask, what they mean by news, and what about.
_ASKS_FOR_NEWS = (
    r"(?:(?:what|whats|show|tell|give|read|get|find|pull up|play|hear|listen to|listening to|put on|start|check|"
    r"look up|"
    r"search(?: for)?|display|provide|fetch|bring|see|watch|let|do|have|got|is there|are there|how about|any|"
    r"i (?:want|need|d like|would like|wanna|am interested in)|i m interested in|can i|may i|"
    r"quelles? (?:sont|est)|quels? (?:sont|est)|c est quoi|qu est ce qu il y a|quoi de neuf|tune|montre[rz]?|mets|"
    r"mettre|"
    r"donne[rz]?|dis|dire|lis|lire|lit|joue[rz]?|affiche[rz]?|trouve[rz]?|cherche[rz]?|lance[rz]?|passe[rz]?|"
    r"je (?:veux|voudrais|souhaite|peux)|j aimerais|ecoute[rz]?|entendre|voir|savoir|connaitre|il y a|y a t il|"
    r"as tu|avez vous|tu as|recherche[rz]?)"
    r"(?: (?:me|us|you|to|up|with|about|on|in|out|know|hear|see|have|get|read|is|s|are|were|moi|nous|dans|de|quoi))* )*"
)
_ANY_NEWS = (
    r"(?:(?:the|a|an|any|some|all|of|new|latest|last|recent|current|today s|todays|this week s|breaking|top|fresh|"
    r"daily|hot|more|important|interesting|main|big|trending|les?|la|l|des|de|du|toutes|dernieres?|derniers|"
    r"principales?|principaux|grandes?|quelques) )*"
)
_WHAT_NEWS = (
    r"(?:news(?: (?:stories|story|headlines?|updates?|reports?|bulletins?|briefings?|articles?))?|headlines?|"
    r"top stories|current (?:events|affairs)|flash briefing|infos|nouvelles|actualites?|actus?|gros titres|"
    r"(?<=les )informations(?! (?:sur|de|du|d|a|au|about|on)\b))"
)
# "Les nouvelles photos" are no news, "les nouvelles sportives" are.
_NEWS_ARE = (
    r"(?:locales?|regionales?|nationales?|internationales?|mondiales?|etrangeres?|sportives?|politiques?|"
    r"economiques?|financieres?|technologiques?|scientifiques?|culturelles?|people|du monde)"
)
_NEWS_WHEN = (
    r"(?: (?:today|now|right now|this (?:morning|evening|week|month)|tonight|yesterday|for today|of (?:today|the day|"
    r"this week|the week)|lately|recently|so far|there|are|du (?:jour|matin|soir|moment)|d aujourd hui|ce (?:matin|"
    r"soir)|"
    r"de (?:la semaine|cette semaine|ce matin|ce soir)|cette semaine|recentes?|aujourd hui))*"
)
_ABOUT = (
    r"(?:about|on|from|in|of|regarding|related to|relating to|concerning|around|for|sur|de|du|des|d|dans|a|au|en|"
    r"concernant|a propos (?:de|du|des)|au sujet (?:de|du|des)|venant de)"
)
# What news can be like, or somebody can do with them. None of this is a subject to read about.
_NO_SUBJECT = (
    r"(?:good|bad|great|sad|fake|no|not|big|bonnes?|mauvaises?|fausses?|i|you|he|she|we|they|it|my|your|his|her|our|"
    r"their|this|that|these|those|mon|ma|mes|ce|cette|ces|and|or|if|when|to|for|with|share|post|send|write|e ?mail|"
    r"mail|forward|spread|open|close|delete|remove|stop|cancel|turn|mute|block|follow|unfollow|copy|save|print|"
    r"notify|alert|notification|notifications|update|warn|remind|subscribe|unsubscribe|tweet|click|scroll|"
    r"partage[rz]?|envoie|envoyer|ecris|ecrire|poste[rz]?|ouvre|ouvrir|ferme[rz]?|supprime[rz]?|arrete[rz]?|"
    r"copie[rz]?|alerte[rz]?|previens|avertis|notifie[rz]?|abonne[rz]?|the|a|an|le|la|les|un|une|des|du|de|"
    r"news|headlines|nouvelles|infos)"
)
_NEWS = re.compile(
    rf"{_ASKS_FOR_NEWS}{_ANY_NEWS}(?P<q>(?P<subject>(?:(?!{_NO_SUBJECT} )\w+ ){{0,3}}?)(?P<news>{_WHAT_NEWS})"
    rf"(?P<adjective>(?: {_NEWS_ARE})?))"
    rf"{_NEWS_WHEN}(?: (?P<link>{_ABOUT}) (?P<about>.+?))?{_NEWS_WHEN}"
)

# Things that carry words, names and addresses.
_CARRIERS = (
    r"(?:e ?mails?|mails?|courriels?|messages?|texts?|sms|textos?|invoices?|factures?|receipts?|recus?|invitations?|"
    r"letters?|lettres?|attachments?|pieces? jointes?|clipboard|presse papiers?|spreadsheets?|sheets?|tableurs?|"
    r"feuilles?|tables?|tableaux?|cells?|cellules?|columns?|colonnes?|rows?|slides?|diapos?|documents?|docs?|pdfs?|"
    r"files?|fichiers?|folders?|dossiers?|notes?|forms?|formulaires?|pages?|screens?|ecrans?|screenshots?|"
    r"captures?(?: d ecran)?|chats?|conversations?|threads?|contracts?|contrats?|reports?|rapports?|calendars?|"
    r"calendriers?|agendas?|lists?|listes?|selection|windows?|fenetres?|tabs?|onglets?|paragraphs?|paragraphes?|"
    r"(?:business )?cards?|cartes? de visite)"
)
_THE = r"(?:the|this|that|these|those|le|la|l|les|ce|cet|cette|ces)"
_MARKED = r"(?:highlighted|selected|copied|underlined)"
_FR_MARKED = r"(?:surligne|selectionne|copie|souligne)e?s?"
_SOMETHING_HERE = re.compile(
    # "the name on the invoice", "l'adresse dans le mail", "the subject of the email", "l'adresse de la facture"
    rf"\b(?:in|from|on|inside|within|dans|sur|depuis) (?:{_THE}|\w+ s) (?:\w+ )?{_CARRIERS}"
    r"(?= (?:from|of|by|that|which|i|we|de|du|d|que|qu|qui)\b|$)|"
    r"\b(?:of the|du|des|de la|de l|au dos du) (?:e ?mails?|mails?|courriels?|messages?|invoices?|factures?|receipts?|"
    r"recus?|invitations?|attachments?|pieces? jointes?|clipboard|presse papiers?|sms|textos?|formulaires?)$|"
    # "this error message", "ce numéro", "the address Paul sent me", "l'adresse que Paul m'a envoyée"
    r"^(?:this|that|these|those|ce|cet|cette|ces) (?:\w+ )?(?:errors?|messages?|names?|address(?:es)?|numbers?|words?|"
    r"phrases?|sentences?|codes?|titles?|erreurs?|noms?|adresses?|numeros?|mots?|titres?)(?: d erreur)?$|"
    r"\b(?:sent|gave|told|showed|texted|e ?mailed|forwarded|wrote) (?:to )?(?:me|us)$|"
    r"\bm (?:a|ont) (?:envoye|donne|dit|montre|ecrit|transfere|transmis)e?s?$|"
    # "the clipboard", "the highlighted sentence", "le mot sélectionné", "what I copied"
    rf"^(?:{_THE} )?(?:clipboard|presse papiers?|selection|e ?mails?|messages?|invoices?|factures?|attachments?|"
    rf"pieces? jointes?)$|\b{_THE} {_MARKED}\b|^{_MARKED} \w+$|\b{_THE} \w+ {_FR_MARKED}$|"
    r"\b(?:i|we) (?:just |have |ve )?(?:copied|selected|highlighted|typed)\b|"
    r"\b(?:j ai|on a|je viens de) (?:copier?|selectionner?|surligner?|taper?)\b"
)
# "How to copy text from the screen" asks how it is done, not for the text.
_HOW_TO = re.compile(r"^(?:how|why|comment|pourquoi)\b")


def stands_for_something_here(words: str) -> bool:
    """Return whether ``words``, which are to be searched for, stand for something in a mail, a table or the clipboard.

    "The name on the invoice" would reach the site as these five words. The planner can read the invoice instead.
    """
    said = _plain(words)
    return bool(_SOMETHING_HERE.search(said)) and not _HOW_TO.match(said)


def about_the_world(said: str) -> bool:
    """Return whether ``said`` asks for something that is in an encyclopedia, a dictionary or the results of today.

    Args:
        said: The question as :func:`openskydive.asides.bare` returns it, without a comma.
    """
    question = _INTRO.sub("", said)
    for pattern in _ABOUT_A_WORD:
        if found := pattern.fullmatch(question):
            # "What does this mean" is about the screen; "translate where is my bag into French" is about the words.
            if re.match(
                r"(?:translate|how \w+ \w+ (?:say|spell|pronounce)|tradui\w+|comment (?:on|dit|dire))\b", question
            ):
                return not _TO_TRANSLATE_HERE.fullmatch(found["q"])
            # "What does CPU stand for" is about the letters.
            return question.endswith(" stand for") or not _POINTS_HERE.search(found["q"])
    found = None if _PRIVATE.search(question) else _ASKS.fullmatch(question)
    # "Tell me when the download is finished" asks to watch for something.
    if found is None or re.match(r"(?:tell me|dis moi) (?:when|quand)\b", said):
        return False
    rest = re.sub(r"\b(?:is|are) there\b|\bil y a\b", "", found["q"])
    named = question.removeprefix("what ").removeprefix("who ").removeprefix("c est quoi ").strip()
    named = re.sub(r"^quel(?:le)?s? ", "", named)
    return not (
        _POINTS_HERE.search(rest)
        or _BARE.fullmatch(named)
        or _BARE.fullmatch(question)
        or _SAID_BY_SOMEBODY.fullmatch(f" {rest}")
        or _GOING_ON.fullmatch(rest)
    )


def points_here(text: str) -> bool:
    """Return whether ``text`` points at something of the owner's or in front: "my", "this photo", "what I copied"."""
    return bool(_POINTER.search(_NO_POINTER.sub(" ", _plain(text))))


def about_their_time(text: str) -> bool:
    """Return whether ``text`` asks what the owner does or whether they are free, which only their calendar knows."""
    return bool(_THEIR_TIME.search(_plain(text)))


def about_the_weather(text: str) -> bool:
    """Return whether ``text`` has a word for the weather and none for a thing that can be warm, such as a processor.

    "Do I need my umbrella on my trip" is then a question about the weather, whoever's umbrella it is.
    """
    said = _NO_POINTER.sub(" ", _plain(text))
    return bool(_WEATHER_WORD.search(_plain(text))) and not _HEAT_IN_HERE.search(said)


def sounds_private(text: str) -> bool:
    """Return whether ``text`` has the words of a question that only somebody's own things can answer."""
    return bool(_PRIVATE.search(_plain(text)))


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", fold(text)).split())


def is_about_this_computer(said: str) -> bool:
    """Return whether anything in ``said``, folded, is about this computer; for what is said around a question."""
    return bool(_ON_THIS_COMPUTER.search(said))


def about_the_news(said: str) -> str:
    """Return what to look for if ``said`` asks for the news, such as "news" or "the elections"; otherwise nothing."""
    found = _NEWS.fullmatch(said)
    if found is None or _PRIVATE.search(said):
        return ""
    about = found["about"] or ""
    if _POINTS_HERE.search(re.sub(r"\bupdates?\b", " ", f"{found['q']} {about}")):
        return ""
    if not about:
        return found["q"]
    # "Sports news from the BBC" keeps both; in "news about the elections" the first word says nothing.
    whole = said[found.start("q") : found.end("about")]
    return whole if found["subject"] or found["adjective"] else about

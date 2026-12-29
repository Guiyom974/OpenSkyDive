"""Finds the request in what people say around it: "could you lower the sound a touch, I'm on the phone".

:func:`core` takes the whole text and a function that understands a request. It tries what is left when an aside at the
beginning or the end is taken away. An aside is a clause that explains something and that starts like one ("I'm", "my
battery is", "because", "j'ai"). Whatever changes the meaning of the request is no aside: a condition ("when the
download is done"), a report ("Paul said"), a negation ("I don't want to"), or a second request.

:func:`put_off` tells a refusal ("not now", "plus tard") and a request for a moment ("hold on") from an answer to a
question.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from openskydive import when
from openskydive.language import fold

MAX_WORDS = 40
_MAX_ASIDE = 16
# How a clause begins that explains something. "I hear" is left out: in "the sound I hear" it belongs to the sound.
_STARTS = re.compile(
    r"(?:oh |ah |ooh |ugh |well |so |sorry |listen |look |and |but |right |okay |ok |no |hey |"
    r"bon |alors |mais |et |desole |allez |non |ben |bah |oui )*"
    r"(?:i m|i am|i ve|i have|i ll|i need|i can t|i can hardly|i can barely|i don t|i didn t|i left|i lost|i forgot|"
    r"i bought|i want|"
    r"i copied|they ve|you ve|it s|it is|it isn t|it won t|it ll|they re|they can t|they are|we re|we are|we ve|"
    r"we have|we can t|"
    r"he s|she s|"
    r"there s|there is|there are|that s|someone s|somebody s|someone is|somebody is|nobody|no one|people are|"
    r"everyone s|"
    r"because|cause|cos|since|as i|as it|as we|so i can|so we can|so that|"
    r"(?:my|our|the|this|these|those) \w+(?: (?!(?:it|he|she|they|we|that)\b)\w+)? (?:is|s|are|isn t|won t|doesn t|"
    r"don t|keeps?|says|has)|"
    r"we (?:lost|need|want|forgot)|while i|while we|while my|during (?:my|the|our)|i love|i like|i hate|i adore|"
    r"i keep|i just|i see|i was|i used|"
    r"so (?:that )?(?:i|we|he|she|they|you|(?:my|our|the) \w+) (?:can|could|don t|doesn t|will|have)|"
    r"to (?:work|relax|sleep|focus|concentrate|cook|study|read|decide|see who|settle)\b|what s going on|"
    r"(?:my|our|the) \w+ (?:died|broke|stopped|crashed)|not (?:this|that) (?:one|song)|"
    r"on (?:sonne|frappe|toque|m appelle|vient)|je (?:file|pars|sors|rentre|m en vais)|pas (?:celle|celui|cette) |"
    r"je suis|je vais|je dois|je veux|je n|je ne|je vois|je comprends|je peux|je reviens|je prefere|je travaille|j ai|"
    r"j en ai|"
    r"j arrive|j en|j etais|c est|c etait|il fait|il est|il y a|il commence|y a|on est|on a|on va|on me|on y|"
    r"on arrive|elle est|elle "
    r"etait|ils sont|ca (?!(?:sous|dans|sur|en|avec|a|au|aux|pour|comme|et|ou|vers|chez)\b)|parce que|parce qu|car|"
    r"comme ca|pour que|quelqu un|faut|puisque|je l|j aime|j adore|je deteste|"
    r"je viens|je me|je m|je sais|j entends|pendant (?:que|qu|ma|mon|mes|la|le)|pour (?:me|m|mieux|savoir|voir|\w+er)|"
    r"histoire de|"
    r"(?:mon|ma|mes|notre|le|la|les|ce|cette|ces) \w+(?: \w+)? (?:est|sont|me|marche|fait|veut|arrive|arrivent|dort|"
    r"dorment|vient|viennent))\b"
)
_CHANGES_IT = re.compile(
    r"\b(?:if|when|whenever|unless|until|till|before|after|once|as soon as|in case|except|instead|"
    r"si|quand|lorsque|jusqu|avant|apres|des que|sauf|a moins|au lieu|"
    # what somebody says, writes or is called
    r"said|says|say|told|tell|asked|ask|wrote|write|writing|called|named|titled|reads|quote|article|email|message|type|"
    r"dit|dis|disait|demande|ecrit|ecris|appelle|intitule|"
    # something to do at the same time
    r"while you|as you|pendant que tu|le temps que tu|"
    # a question of its own
    r"what (?:do|does|did|would|should)|how (?:do|does|did|to|would|should)|why (?:do|does|did)|"
    r"qu est ce qu\w*|comment (?:on|je|tu|il|elle|faire)|est ce qu\w*|"
    # another request
    r"open|close|send|search|find|click|save|print|delete|remind|create|copy|paste|move|download|start|launch|"
    r"ouvre|ferme|envoie|cherche|trouve|clique|enregistre|imprime|supprime|rappelle|cree|copie|colle|deplace|lance)\b"
)
# Words of a report that report nothing: "I didn't get what he said", "they keep asking me for it".
_HARMLESS = re.compile(
    r"\b(?:what (?:he|she|they|you|it|we) (?:just )?(?:said|say|says)|ce qu(?: il| elle| ils| on|e tu)? (?:a |ont |"
    r"as )?"
    r"(?:dit|disent)|on me (?:la |le |l )?demande|ca me dit|they (?:keep )?ask(?:ed|ing)?(?: me)?(?: for it)?)\b"
)
_PEOPLE = re.compile(
    r"(?:oh |ah |so |sorry |and |but |right |ok |okay |bon |alors |mais |desole )*(?:because |cause |parce que |car )?"
    r"(?:i |we |my (?:boss|wife|husband|mum|mom|dad|kids?|baby|son|daughter|colleagues?)|someone|somebody|people|"
    r"everyone|nobody|je |j |on |quelqu un|mon (?:chef|mari|fils|bebe|collegue)|ma (?:femme|fille|mere|collegue)|"
    r"mes (?:enfants|collegues|parents))"
)
# How a request begins. "The speakers" and "off the Wi-Fi" are only the end of one.
_BEGINS = re.compile(
    r"(?:(?:please|just|so|then|now|and|ok|okay|hey|well|oh|ugh|no|wait|quick|quickly|maybe|alors|donc|du coup|bon|"
    r"vas y|allez|stp|s il te plait|juste|dis|dis moi|et|non|attends|tiens|finalement|en fait)\b ?)*"
    r"(?:can|could|would|will|do|does|is|are|am|have|has|how|what|which|who|when|where|why|let|turn|switch|put|set|"
    r"make|"
    r"get|give|show|tell|bring|take|tone|cut|kill|mute|unmute|lock|pause|play|resume|stop|start|skip|next|go|shut|"
    r"restart|reboot|sleep|sign|log|increase|raise|lower|reduce|decrease|crank|bump|boost|dim|brighten|enable|"
    r"disable|activate|deactivate|connect|disconnect|pair|share|clear|empty|wipe|free|clean|hide|minimi[sz]e|undo|"
    r"cancel|don t|keep|leave|flip|roll|pick|grab|capture|record|screenshot|dark|light|night|airplane|flight|louder|"
    r"quieter|brighter|darker|dimmer|silence|volume|check|convert|calculate|add|divide|split|hook|i d like|i want|"
    r"tu|peux|pourrais|vous|est|quel|quelle|quels|quelles|combien|comment|qui|quoi|ou|pourquoi|y a|il y a|il reste|"
    r"c est|mets?|mettez|met|mettre|baisse|monte|augmente|diminue|reduis|coupe|remets|eteins|allume|rallume|arrete|"
    r"relance|reprends|lance|joue|passe|saute|change|active|desactive|reactive|verrouille|bloque|ferme|redemarre|"
    r"deconnecte|connecte|associe|partage|vide|efface|libere|nettoie|fais|montre|affiche|donne|dis|raconte|annule|"
    r"there s no|there s nothing|nothing|no sound|garde|laisse|empeche|prends|capture|enregistre|filme|cache|agrandis|"
    r"eclaire|rends|enleve|retire|tire|calcule|"
    r"hang|wait|jump|hold|fast|rewind|repeat|loop|help|hit|use|back|sound|brightness|bluetooth|wifi|wi fi|"
    r"load|reload|refresh|scroll|zoom|un peu|un poil|actualise|recharge|descends|remonte|chanson|morceau|pile|heads|"
    r"stoppe|avance|recule|reviens|melange|regle|aide|repete|rembobine|sors|"
    r"ressors|vire|cale|pousse|"
    r"planque|ramene|j ai|convertis|faut|il faut|faudrait|j aimerais|je voudrais|je veux|plus|moins|pause|stop|"
    r"silence|chut)\b"
)
_GOES_ON_AFTER = re.compile(r"\b(?:that|which|who|whose|where|of|the|a|an|que|qu|qui|dont|ou|de|d|du|des|le|la|les)$")
# "The page is blank, relaunch it" is about the page, and "relaunch it" alone would be about the music.
_ANOTHER_THING = re.compile(
    r"\b(?:the|my|this|that|la|le|l|mon|ma|ce|cet|cette) (?:web )?(?:page|site|website|tab|window|document|file|"
    r"printer|"
    r"phone|app|program|game|router|onglet|fenetre|fichier|imprimante|telephone|appli|application|programme|logiciel|"
    r"jeu|"
    r"box)\b"
)
_IT = re.compile(r"\b(?:it|them|la|le|les|ca)$")
_NOT_YET = re.compile(r"\b(?:pas|plus|jamais|rien)$")
_GOES_ON = re.compile(r"(?:que|qu|de|d|(?!(?:tu|vous|peux)\b)\w+(?:er|ir|ettre|eindre|oir)\b)")
# A clause that ends like this is not finished; the "request" behind it belongs to it.
_OPEN_END = re.compile(
    r"\b(?:to|that|how|why|what|which|and|or|but|the|a|an|of|for|about|with|on|in|at|by|from|like|not|never|always|"
    r"just|"
    r"i|you|he|she|we|they|it|who|my|your|his|her|their|can|could|should|would|will|must|may|might|shall|do|does|did|"
    r"don t|doesn t|didn t|can t|won t|shouldn t|couldn t|wouldn t|isn t|aren t|wasn t|let|make|made|want|need|be|"
    r"been|is|"
    r"are|was|were|have|has|had|than|as|"
    r"a|de|d|que|qu|comment|pourquoi|quoi|et|ou|mais|le|la|les|l|un|une|des|du|pour|sur|dans|par|avec|sans|"
    r"awfully|very|really|so|too|pretty|quite|rather|less|more|tres|trop|vraiment|assez|moins|"
    r"toujours|je|j|tu|il|elle|on|nous|vous|ils|elles|se|s|me|m|te|t|ne|n|peux|peut|dois|doit|veux|veut|faut|est|sont|"
    r"etait|ai|as|plus|fais|fait|faire|laisse|"
    # The verb of the request: "I can't turn | off the Wi-Fi" is one clause.
    r"turn|turning|turned|switch|switching|switched|put|putting|shut|shutting|set|setting|get|getting|bring|take|tone|"
    r"mute|unmute|lock|unlock|pause|play|stop|skip|show|hide|raise|lower|increase|decrease|reduce|enable|disable|"
    r"activate|deactivate|toggle|adjust|change|check|empty|restart|connect|disconnect|minimize|maximize|"
    r"eteins|eteint|eteindre|coupe|coupes|couper|mets|met|mettre|baisse|baisses|baisser|monte|montes|monter|augmente|"
    r"augmenter|active|activer|desactive|desactiver|allume|allumer|verrouille|verrouiller|vide|vider|affiche|afficher|"
    r"passe|passer|arrete|arreter|redemarre|redemarrer|change|changer|regle|regler|remets|remettre|reduis|reduire)$"
)

# "I don't use | dark mode": the verb has its object in what looks like a request. With a comma after it, "it's the song
# I hate, skip it", the clause is finished.
_WANTS_AN_OBJECT = re.compile(
    r"\b(?:hate|love|enjoy|prefer|use|uses|using|used|stand|support|supports|supporting|needs?|no|any|got|supported|"
    r"deteste|detestes|aime|aimes|adore|utilise|utilises|supporte|supportent|prefere|aucun|aucune)$"
)
# "I'm leaving in an hour, lock the computer then" is an order for later, which "lock the computer" is not.
_A_TIME = re.compile(
    r"\b(?:in|dans) (?:\w+ ){1,3}(?:hours?|hrs?|minutes?|mins?|days?|heures?|jours?)\b|"
    r"\b(?:at|by|a|vers) (?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|noon|midnight|half|"
    r"quarter|une|deux|trois|quatre|cinq|sept|huit|neuf|dix|onze|midi|minuit)\b|"
    r"\b(?:tomorrow|tonight|soon|later|demain|ce soir|bientot|plus tard)\b"
)
_AT_THAT_TIME = re.compile(r"\b(?:then|by then|at that time|a ce moment la|a ce moment|alors)$")


# Whom people call before they ask. "Google" alone is a verb in "google the weather", but not in "google, can you ...".
_CALLED = (
    r"(?:(?:hey|ok|okay|hi|hello|dis|salut),? (?:google|siri|alexa|cortana|computer)|alexa|siri|cortana|"
    r"google(?= (?:please|(?:can|could|would|will|do|are) you|tell me|remind me|wake me|i (?:want|need)|"
    r"set (?:an?|the|my)|turn (?:on|off|up|down|the|my)|play (?:some|the|my|an?)|start (?:the|my|an?)|"
    r"stop|mute|unmute|call (?:my|the)|open (?:the|my)|send|tu peux|peux tu|mets|rappelle|reveille|allume|eteins)\b))"
)
_CALLED_FIRST = re.compile(rf"^{_CALLED}\b[ ,]*(?=\w)")
# What people say around a request; it changes nothing about it.
_POLITE_START = re.compile(
    rf"^(?:{_CALLED}\b,? ?|"
    r"(?:please|kindly|hey|hi|yo|ok|okay|so|and|also|oh|alright|well|quickly|just|(?:can|could|would|"
    r"will) you(?: please)?|"
    r"i (?:want|need) you to|i d (?:like|love) you to|go ahead and|s il te plait|s il vous plait|stp|bon|alors|et|dis"
    r"(?= (?:tu|peux|mets|rappelle|reveille))|est ce que tu (?:peux|pourrais)|tu (?:peux|pourrais|veux bien)|"
    r"(?:peux|pourrais) tu|j aimerais que tu|je voudrais que tu|il faut que tu|faut que tu|n oublie pas de|pense a)"
    r"\b,? ?|"
    r"(?:(?:pouvez|pourriez) vous|vous (?:pouvez|pourriez)|veuillez|would you|"
    r"i would like you to|let me know(?= the))\b,? ?"
    r")+"
)
_POLITE_END = re.compile(
    r"(?:,? ?\b(?:please|thanks|thank you|for me|s il te plait|s il vous plait|stp|merci|pour moi|okay|ok|"
    r"(?:can|could) you wake me(?: up)?|tu peux me reveiller))+$"
)


def uncalled(said: str) -> str:
    """Return ``said``, in small letters, without "hey Siri" or another name that people call before they ask."""
    return _CALLED_FIRST.sub("", said)


def bare(text: str) -> str:
    """Return ``text`` folded by :func:`openskydive.when.fold` and without the polite words around the request.

    Nothing is left of "OK, thanks"; then the words stay, because they may answer something.
    """
    said = when.fold(text)
    core = _POLITE_START.sub("", re.sub(r" ?,(?=\s|$)", " ,", said))
    return " ".join(_POLITE_END.sub("", core).split()).strip(" ,") or said.replace(",", "")


_BEFORE_A_NO = r"(?:(?:no|non|oh|ah|um|uh|euh|well|bon|sorry|desole|actually|en fait|ok|okay|hmm|mmh) )*"
_AFTER_A_NO = (
    r"(?: (?:thanks|thank you|merci|please|never ?mind|forget it|laisse tomber|for now|now|then|about it|it|that|this|"
    r"all|of those|pour l instant|pour le moment|finalement|of them))*"
)
_DECLINES = re.compile(
    rf"{_BEFORE_A_NO}(?:no|nope|nah|non|neither|none|nothing|rien|aucun|aucune|never ?mind|cancel|stop|forget|leave|"
    r"drop|skip|annule|laisse(?: tomber)?|tant pis|oublie|not (?:now|yet|today|right now|sure)|"
    r"(?:maybe |a bit )?later(?: maybe)?|another time|some other time|i (?:don ?t|do not) (?:know|care|want (?:it|to|"
    r"anything))(?: (?:yet|anymore))?|i m not sure|dunno|no idea|i have no idea|i (?:have )?changed my mind|"
    r"(?:that s|that is|that ll be) (?:all|it|fine|ok|okay)|no (?:worries|problem|need)|"
    r"nothing (?:else|more)|i m (?:good|fine|okay|ok)|"
    r"(?:ce n est )?pas la peine|ca (?:ira|va aller)|"
    r"pas (?:maintenant|tout de suite|encore|aujourd hui)|(?:peut etre )?plus tard|une autre fois|"
    r"(?:je |j )?(?:ne |n )?(?:sais|en sais) (?:pas|rien|plus)(?: encore)?|(?:je n ai |j ai )?aucune idee|"
    r"(?:j ai|je) change d avis|c est (?:tout|bon)|rien d autre|(?:je n en|j en) veux (?:pas|plus))"
    rf"{_AFTER_A_NO}"
)
_WAITS = re.compile(
    rf"{_BEFORE_A_NO}(?:(?:hold|hang) on|wait|one|just an?|(?:give|gimme)(?: me)? an?|let me (?:think|see|check)|"
    r"attends|attendez|patiente|un|une|deux|laisse moi|donne moi)"
    r"(?: (?:a|an|un|une|petit|petite|deux|sec|second|seconds|seconde|secondes|moment|minute|minutes|instant|bit|"
    r"reflechir|voir|verifier|about it|for (?:a|one)|please|s il te plait))*"
)
_FRENCH_NO = re.compile(
    r"\b(?:non|rien|aucune?|annule|laisse|tant pis|oublie|pas|plus tard|autre fois|sais|avis|c est|veux|attends|"
    r"attendez|patiente|une|deux|merci|instant|reflechir)\b"
)
_ONLY_A_NUMBER = frozenset({"one", "un", "une", "deux", "just a", "just an", "laisse moi", "donne moi"})


def declines(text: str) -> bool:
    """Return whether ``text`` as the answer to a question means that nothing is to be done: "not now", "laisse"."""
    return _DECLINES.fullmatch(_simple(text)) is not None


def put_off(text: str, *, french: bool) -> tuple[str, bool] | None:
    """Return what to say if ``text`` answers a question with "hold on" or "not now", and whether it stays open.

    Args:
        text: What was said after the question.
        french: Whether the question was asked in French.

    Returns:
        ``None`` if the words may be an answer or another request.
    """
    said = _simple(text)
    french = french or _FRENCH_NO.search(said) is not None
    if said not in _ONLY_A_NUMBER and _WAITS.fullmatch(said):
        return "Prends ton temps." if french else "Take your time.", True
    if declines(text):
        return "D'accord." if french else "Okay.", False
    return None


def _simple(text: str) -> str:
    """Return ``text`` in small letters without accents and punctuation; an apostrophe is a space."""
    return " ".join(re.sub(r"[^a-z0-9%]+", " ", fold(text).casefold()).split())


def is_aside(clause: str, *, before: str = "") -> bool:
    """Return whether ``clause`` only explains a request, and whether it is a finished clause of its own.

    Args:
        clause: The words that may be an aside.
        before: The request, if it comes after the aside.
    """
    said = _simple(clause)
    if not 2 <= len(said.split()) <= _MAX_ASIDE or not _STARTS.match(said):
        return False
    if _CHANGES_IT.search(_HARMLESS.sub(" ", said)):
        return False
    if not before:
        return True
    request = _simple(before)
    if _ANOTHER_THING.search(said) and _IT.search(request):
        return False
    if _AT_THAT_TIME.search(request) and _A_TIME.search(said):
        return False
    if _WANTS_AN_OBJECT.search(said) and not clause.rstrip().endswith((",", ".", ";", "!", "?")):
        return False
    if _OPEN_END.search(re.sub(r"\b(?:celle|celui|celles|ceux) la$", "", said)) or not _BEGINS.match(request):
        return False
    # "Je comprends pas" is finished; "je veux pas | que tu coupes" and "je veux pas | couper" go on.
    return not (_NOT_YET.search(said) and _GOES_ON.match(request))


def core[T](text: str, understand: Callable[[str], T | None], *, about_people: bool = False) -> T | None:
    """Return what ``understand`` makes of ``text`` without an aside; ``None`` if there is no aside or no request.

    Args:
        text: The whole of what was said.
        understand: Returns the meaning of a request, or ``None`` if it does not understand all of it.
        about_people: Accept only asides about somebody ("I'm on the phone"), none about a thing.
    """
    words = text.split()
    if len(words) > MAX_WORDS:
        return None
    # The longest request first, so that as little as possible is taken away.
    for length in range(len(words) - 2, 0, -1):
        first, rest = " ".join(words[:length]), " ".join(words[length:])
        if (
            is_aside(rest)
            # "The sound of the video that | I'm editing" is one clause.
            and _GOES_ON_AFTER.search(_simple(first)) is None
            # "My screen is too dark, I can hardly read it" says it with a statement.
            and (_BEGINS.match(_simple(first)) or _STARTS.match(_simple(first)))
            and (not about_people or _PEOPLE.match(_simple(rest)))
            and (found := understand(first))
        ):
            return found
        aside, last = " ".join(words[:-length]), " ".join(words[-length:])
        if (
            is_aside(aside, before=last)
            and (not about_people or _PEOPLE.match(_simple(aside)))
            and (found := understand(last))
        ):
            return found
    return None

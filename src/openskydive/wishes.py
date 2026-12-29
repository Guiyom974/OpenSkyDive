"""Understands what people ask of a computer every day, however they say it, in English and French.

:func:`understand` turns "it's too loud", "turn the sound down a bit" and "baisse un peu le son" into the same
:class:`Wish`. No sentence is stored as a whole. Three steps do it:

1. Numbers, lengths of time and times of day are taken out ("30 percent", "in 20 minutes", "at 11 tonight").
2. Every other word or phrase is looked up in :data:`_WORDS`, which says what it can mean: "louder" means *volume* and
   *up*, "ordi" means *pc*, "could you" means nothing, and "full" means either *max* or *full*.
3. A rule in :data:`_RULES` names the meanings that make up an action. It fits only if **every** word is accounted for.

The last point keeps this safe: with one word that is not known, such as "don't", "how do I" or "in the document", there
is no wish and the request is planned as usual. The one exception is the name of a program, as in "turn down Spotify",
which whoever carries the wish out has to recognise. A question or a report ("did I turn off the wifi?", "I muted the
sound") has the words of an order and is none: :func:`is_no_order` keeps it from changing anything.

To teach another phrase, add it to the line with its meaning. To teach another action, add its name to :data:`Do` and a
rule. This module knows nothing about the computer; :mod:`openskydive.everyday` carries wishes out.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Literal, get_args

from openskydive import asides, newfolder
from openskydive.language import fold
from openskydive.numerals import in_digits
from openskydive.when import parse_duration, read_clock

Do = Literal[
    "volume_up", "volume_down", "volume_set", "volume_tell", "mute", "unmute", "no_sound", "sound_output",
    "mic_on", "mic_off", "mic_tell",
    "play", "pause", "next", "previous", "restart_track", "seek", "shuffle", "repeat_track", "what_plays",
    "brighter", "dimmer", "brightness_set", "brightness_tell", "night_light", "dark", "light", "screen_off",
    "text_size", "pointer", "wallpaper",
    "screenshot", "screenshot_window", "screenshot_area", "last_screenshot", "screenshots_folder", "record_screen",
    "lock", "sleep", "restart", "shut_down", "cancel_shutdown", "sign_out", "stay_awake", "may_sleep", "battery_saver",
    "wifi_on", "wifi_off", "wifi_list", "network_tell", "no_internet", "bluetooth_on", "bluetooth_off",
    "bluetooth_tell", "bluetooth_add", "airplane", "hotspot",
    "battery", "disk", "load", "address", "about", "version", "updates", "uptime", "camera_use",
    "clipboard_tell", "clipboard_clear", "clipboard_history",
    "bin_empty", "bin_tell", "bin_restore", "free_space",
    "quiet", "show_desktop", "windows_back", "new_folder",
    "help", "did_what", "undo", "more", "less",
    "there", "joke", "coin", "dice", "number", "thanks", "hello", "how_are_you",
    # about the window or the page in front; see IN_FRONT
    "close_window", "close_this", "minimize_window", "maximize_window", "restore_window", "left_half", "right_half",
    "other_screen", "previous_window", "page_back", "page_forward", "refresh", "new_tab", "close_tab", "reopen_tab",
    "next_tab", "previous_tab", "bookmark", "zoom_in", "zoom_out", "scroll_down", "scroll_up", "page_top",
    "page_bottom", "copy", "select_all", "save", "print",
]  # fmt: skip
Size = Literal["bit", "some", "lot"]
# What needs the window or the page in front, and the plain command that :mod:`openskydive.quick` carries out for it.
# The table here only adds more ways to say it; the policy and the guard see the same action as for the plain command.
IN_FRONT: dict[Do, str] = {
    "close_window": "close this window",
    "close_this": "close this",
    "minimize_window": "minimize this window",
    "maximize_window": "maximize this window",
    "restore_window": "restore this window",
    "left_half": "put this window on the left",
    "right_half": "put this window on the right",
    "other_screen": "move this window to the other screen",
    "previous_window": "go to the previous window",
    "page_back": "go back",
    "page_forward": "go forward",
    "refresh": "refresh the page",
    "new_tab": "new tab",
    "close_tab": "close this tab",
    "reopen_tab": "reopen the closed tab",
    "next_tab": "next tab",
    "previous_tab": "previous tab",
    "bookmark": "bookmark this page",
    "zoom_in": "zoom in",
    "zoom_out": "zoom out",
    "scroll_down": "scroll down",
    "scroll_up": "scroll up",
    "page_top": "scroll to the top",
    "page_bottom": "scroll to the bottom",
    "copy": "copy this",
    "select_all": "select all",
    "save": "save this",
    "print": "print this page",
}
# These mean something only while a browser is in front; elsewhere the planner decides.
IN_BROWSER: frozenset[Do] = frozenset({
    "refresh", "new_tab", "close_tab", "reopen_tab", "next_tab", "previous_tab", "bookmark",
})  # fmt: skip

# These tell something, look into a complaint or open a page. Everything else changes the computer.
_ONLY_TELLS: frozenset[Do] = frozenset({
    "volume_tell", "no_sound", "mic_tell", "what_plays", "brightness_tell", "text_size", "pointer", "wallpaper",
    "last_screenshot", "screenshots_folder", "wifi_list", "network_tell", "no_internet", "bluetooth_tell",
    "bluetooth_add", "battery", "disk", "load", "address", "about", "version", "updates", "uptime", "camera_use",
    "clipboard_tell", "clipboard_history", "bin_tell", "bin_restore", "free_space", "help", "did_what", "there", "joke",
    "coin", "dice", "number", "thanks", "hello", "how_are_you",
})  # fmt: skip
# What answers a question about the thing that an action would change.
_TELLS_ABOUT: dict[Do, Do] = {
    **dict.fromkeys(("volume_up", "volume_down", "volume_set", "mute", "unmute"), "volume_tell"),
    **dict.fromkeys(("mic_on", "mic_off"), "mic_tell"),
    **dict.fromkeys(("brighter", "dimmer", "brightness_set"), "brightness_tell"),
    **dict.fromkeys(("wifi_on", "wifi_off"), "network_tell"),
    **dict.fromkeys(("bluetooth_on", "bluetooth_off"), "bluetooth_tell"),
    **dict.fromkeys(("play", "pause"), "what_plays"),
}

MAX_CHARS = 200
# How far "skip ahead" goes when no length is said.
SEEK_S = 15.0


@dataclass(frozen=True)
class Wish:
    """One everyday action, with what was said about it."""

    do: Do
    # A percentage, or how much to change by if ``relative``.
    number: int | None = None
    relative: bool = False
    # When, or for how long if ``lasting``; for ``seek`` how far, backwards below zero.
    seconds: float | None = None
    lasting: bool = False
    # Hour, minute, and whether the hour is certain ("at 11" can be the morning or the evening).
    at: tuple[int, int, bool] | None = None
    # How many days after today ``at`` is, if a day was said.
    days: int = 0
    size: Size = "some"
    # The program that is meant, in small letters; whoever acts has to know it.
    name: str = ""
    # The switch is to be turned off, for actions that have no name of their own for that.
    off: bool = False
    span: tuple[int, int] | None = None
    # False if the words are too short to be certain, such as "pause" while nothing plays.
    sure: bool = True
    # "Turn it up" does not say what; it is the sound unless something else was just changed.
    vague: bool = False
    french: bool = False
    # The folder that is to be made; its name is the owner's and not in the word table.
    folder: newfolder.NewFolder | None = None


# What words mean, one meaning a line: "meanings : English phrases | ... || French phrases | ...". Phrases are written
# without accents, and an apostrophe is a space. A line without a meaning lists words that change nothing.
_WORDS = """
 : please | pls | could you | can you | would you | will you | you know | i d like you to | i want you to |
 i d like to | i want to | i need to | i would like to | i want | i d like | let me | let s | hey | ok | okay | um |
 umm | uh | er | erm | hmm | well | so | just | maybe | perhaps | kindly | the | a | an | my | your | this | that |
 these | those | of | for me | to | now | right now | quickly | if that s ok | if that s okay | if you can |
 if possible | actually | then | would you mind | do you mind | go ahead and | whole | current | currently |
 completely | turn | turning | put | putting | set | setting | make | making | switch | switching | get | give me |
 in | at | from | with | it s | its | i | me | there | seriously | also | too | as well | only this | only the |
 on the computer | on my computer | on this computer | on the pc | on my pc | on this pc | on my laptop |
 on the laptop | in here | here | for | thing | stuff | some | any | only | i m stepping away | i m leaving |
 i missed it | wait | hold on | i m presenting | i m going to bed | everywhere | today | alright | right |
 all right | mode | level | don t worry | our | do | did | has | been | was | will | be | much | which | s |
 i think | a sec | real quick | for a moment | for a second | ooh | ah | oh | hang on | you can | can i |
 at the moment | or not | for now | for a bit | for a while | should do it | will do | would do | have a look |
 take a look | what s going on | i bought | i just bought | i just got | the way | instead of | rather than |
 i took | that i took | the one i took | as long as you can | as long as possible | as much as you can |
 as much as possible | one more time | if you don t mind | would be great | thanks | itself | same | quick |
 quickly now | for a sec | no more than that | not more than that | no more | ugh | argh | oh no | no way | oops |
 whoops | it s stuck | it s frozen || avec | seulement | s il te plait | s il vous plait | stp | svp | tu peux |
 tu pourrais | peux tu | pourrais tu | vous pouvez | pouvez vous | pourriez vous | vous pourriez | veuillez |
 est ce que tu peux | est ce que tu pourrais |
 est ce que vous pouvez | j ai besoin que tu | j ai besoin que vous | j aimerais que tu | j aimerais bien que tu |
 je voudrais que tu | je veux que tu |
 j aimerais | je voudrais | je veux | euh | ben | bah | bon | alors | genre | juste | peut etre | le | la | les | l |
 un | une | des | du | de | d | mon | ma | mes | ton | ta | tes | ce | cet | cette | ces | a | au | aux | en | sur |
 dans | pour | pour moi | moi | maintenant | vite | la maintenant | si ca te derange pas | si c est possible |
 si tu peux | si possible | mets | mettre | met | mettez | mettes | passe | passer | passes | fais | faire | faites |
 fasses | regle | regler | sur le pc | sur mon pc | sur l ordi | sur mon ordi | sur l ordinateur |
 sur mon ordinateur | sur ce pc | je m absente | je m en vais | je pars | attends | je vais dormir | j ai rate |
 mode | niveau | c est | il | on | y a | il y a | puis | ensuite | hein | tout de suite | s | partout | va | que |
 qu | ca | me | te | je | j | ai | quand meme | l application | application | appli | vas y | allez | ah | oh | tu |
 vous | d accord | finalement | en fait | comme ca | ou pas | aujourd hui | ici | plutot que | ou je suis |
 fais en sorte que | faudrait | faut | il faut | il faudrait | reglage | reglages | tout ca | en dernier | deja |
 a faire | que j ai faite | que j ai prise | que j ai fait | que je viens de faire | je viens d acheter |
 j ai achete | jusqu a nouvel ordre | pas plus | ca ira | ca suffira | ca suffit | attends attends | oh non |
 oh la la | pff | tiens | du tout | uniquement | oups | houla | c est bloque | ca bloque | elle est bloquee |
 c est plante
it : it | that one | this one | it all || celle la | celui la | le | la
ask : what | what s | what is | whats | what are | tell me | how much | how many | how | show me | show | check |
 which | do i have | is there | are there | how s | say | where | where s | where is | where are | when | read |
 why | why is | look if | look whether | see if | check if | have i got | have we got | have you got || quel |
 quelle | quels | quelles | combien | c est quoi | qu est ce que | qu est ce qui | dis moi | donne moi | montre moi |
 montre | affiche | est ce que | j ai quoi | ou est | ou sont | elles sont ou | il est ou | quand | lis | lis moi |
 il me reste | il reste | me reste t il | reste t il | pourquoi | quoi | c est combien | y a t il | j ai combien |
 regarde | regarde si | regarde s il y a | tu peux regarder | tu peux regarder si | tu peux voir si | verifie |
 verifie si | y a quoi | y a quoi comme | elle est ou | il est passe ou | ou j ai mis | savoir | dis
is : is | are | isn t | s it | am i | does || est | es | suis | sont | j ai | t as | tu as
have : i have | i ve | we have | do i have left | left | have left | have i got left | have i got |
 have we got left | i ve got left | got left || il me reste | reste
volume : volume | sound | sounds | audio | volume level | sound level | sound volume | loudness | speaker volume |
 speakers volume | volume of the speaker | volume of the speakers | volume on the speakers | speaker sound
 || son | sons | volume | niveau sonore | volume sonore | niveau du son | niveau du volume | volume du haut parleur |
 volume des haut parleurs | volume des hauts parleurs | volume des enceintes | volume de l enceinte |
 son des enceintes | son des haut parleurs
volume max : as loud as possible
volume up : louder | too quiet | too low to hear | i can hardly hear it | i can hardly hear | i can barely hear it |
 i can t hear it well | hard to hear | speak up | crank it up | crank up | not loud enough | pump it up |
 speak louder | talk louder | raise your voice | i can barely hear | a bit quiet | bit quiet | so quiet | too soft |
 very quiet || plus fort | pas assez fort |
 trop bas | j entends pas bien | je n entends pas bien | je n entends presque rien | j entends presque rien |
 j entends mal | parle plus fort | parlez plus fort | hausse le ton | trop faible | plus de son | un peu bas | pas fort
volume down : so loud | very loud | really loud || si fort | tellement fort
volume down : quieter | too loud | softer | less loud | not so loud | my ears | too noisy | keep it down |
 way too loud | speak quieter | speak softer | talk quieter | lower your voice | speak more quietly |
 hurting my ears
 || moins fort | trop fort | parle moins fort | parlez moins fort | parle plus doucement | baisse le ton |
 baisser le ton | ca me casse les oreilles | mes oreilles | pas si fort | plus doucement | moins de bruit |
 trop de bruit | plus bas
it up : turn it up | turn that up | turn this up | bring it up | bring that up | turn it back up || monte le |
 monte ca | monte moi ca
it down : turn it down | turn that down | turn this down | tone it down | bring it down | bring that down |
 tone that down | put it down a bit || baisse le | baisse ca | baisse moi ca | baisse la
up : up | turn up | raise | increase | higher | boost | bump up | crank | go up | turned up
 || monte | monter | montes | augmente | augmenter | augmentes | hausse | hausser | plus haut | remonte | remonter
down : down | turn down | lower | reduce | decrease | drop | go down | turned down | bring down | cut down
 || baisse | baisser | baisses | diminue | diminuer | diminues | reduis | reduire | descends | rabaisse
on : on | turn on | switch on | enable | activate | start | turned on | on again | put on | working || active |
 activer |
 actives | allume | allumer | activee | active | allumee | rallume | rallumer | reactive | reactiver |
 mets en marche |
 en marche | marche
off : off | turn off | switch off | disable | deactivate | kill | cut | shut off | turned off | cut off |
 get rid of | remove | shut
 || desactive | desactiver | eteins | eteindre | coupe | couper | coupes | enleve | enlever | retire | arrete |
 arreter | coupee | eteinte | vire
back : back | back on | again | once more || remets | remettre | de nouveau | a nouveau | encore une fois
bit : a bit | a little | a little bit | slightly | a touch | a tad | a notch | somewhat |
 just a bit | a smidge | gently || un peu | un petit peu | un tout petit peu | legerement | un poil | un chouia |
 un cran
lot : a lot | much | way | really | a lot more | by a lot | loads | very | far || beaucoup | vachement | nettement |
 bien | carrement | vraiment | tres
more : more | even more | some more | further || plus | encore | davantage
even : even || encore
less : less | less than that | not that much | not so much || moins | moins que ca | pas autant | pas tant
no : no | nope | nah || non
max : max | maximum | full | maximal | all the way up | highest | fully | as high as it goes |
 all the way || a fond | au maximum | au max | maximale | plein | le plus fort possible | au plus haut | a bloc
min : min | minimum | lowest | all the way down | as low as possible || au minimum | au plus bas | minimale | tout bas
half : half | halfway | half way | fifty fifty || moitie | a moitie | a la moitie | mi hauteur
mute : mute | silence | mute the sound | shush | quiet please | silent | muted || muet | en sourdine | sourdine |
 silencieux | chut | en muet | rends muet
unmute : unmute | un mute | turn the speakers back on | turn the speaker back on | turn the speakers on again ||
 enleve la sourdine | retire la sourdine | reactive le haut parleur | reactive les haut parleurs |
 reactive les enceintes | rallume les enceintes | rallume le haut parleur | rallume les haut parleurs
nosound : i can t hear anything | i hear nothing | no sound | there s no sound | there is no sound | no audio |
 i have no sound | i don t hear anything | i can t hear a thing | sound isn t working | sound is not working |
 sound doesn t work | sound stopped working | audio isn t working | audio is not working | sound not working |
 nothing coming out of the speakers | nothing coming out of my speakers | nothing comes out of the speakers |
 no sound coming out | sound is gone | sound has gone | sound s gone | lost the sound | i ve lost the sound |
 i ve got no sound || je n entends rien | j entends rien | pas de son | y a pas de son | il n y a pas de son |
 plus de son du tout | j ai plus de son | je n ai plus de son | y a plus de son | son ne marche pas |
 son marche pas | ca marche pas le son | son ne marche plus | son marche plus | aucun son | je n ai pas de son |
 j ai pas de son | aucun son qui sort | y a aucun son | y a aucun son qui sort | son qui sort pas |
 aucun son ne sort | rien ne sort des enceintes | j ai aucun son | son a disparu
output : speakers | speaker | headphones | headphone | headset | earbuds | earphones | airpods | sound output |
 audio output | output device | loudspeakers | external speakers | not out loud | not the speakers |
 not on the speakers | not through the speakers || casque | ecouteurs | enceintes | enceinte | haut parleurs |
 haut parleur | sortie audio | sortie son | pas sur les haut parleurs | pas sur les enceintes
through : through | play through | play the sound through | play sound through | change | hear it in |
 hear it through | hear this in | hear that in | hear it on || change | ecouter dans | ecouter sur | l entendre dans
mic off : mute me | mute myself | put me on mute || mets moi en muet | mets moi en sourdine | mute moi
mic on : unmute me | unmute myself | un mute me | take me off mute || enleve moi du muet | demute moi
mic is : am i muted | am i on mute | am i still muted | am i unmuted | can they hear me ||
 je suis en muet | suis je en muet | est ce que je suis en muet | est ce qu on m entend | on m entend
incall : stop my video | start my video | turn off my video | turn on my video | turn my video off |
 turn my video on | switch off my video | switch on my video | cut my video | disable my video | enable my video ||
 coupe ma video | coupez ma video | arrete ma video | eteins ma video | allume ma video | rallume ma video |
 active ma video | reactive ma video | desactive ma video
mic : microphone | mic | mike | microphones || micro | microphone | micros
music play : play some music | put on some music | put some music on | put on music | play me some music |
 i want to listen to music || mets de la musique | mets un peu de musique | mets moi de la musique | un peu de musique
music : music | song | songs | video | videos | track | tracks | tune | movie | film | podcast | playback |
 playlist | album | clip | radio | same song | same track | tunes | episode | episodes || musique | chanson |
 chansons | morceau |
 morceaux | chanson en cours | morceau en cours | titre en cours | titre | video | videos | piste | film | podcast |
 clip | zik | son morceau | episode | episodes
newest music : last album | last podcast | last playlist | last movie | last film | last video | last episode ||
 dernier album | dernier podcast | derniere playlist | dernier film | derniere video | dernier episode
remove music : remove playlist | remove my playlist | remove the playlist | remove this playlist | remove song |
 remove this song | remove the song | remove this track | remove this album | remove the album
play : play | resume | unpause | play some | start playing | resume playing | keep playing
 || joue | jouer | lecture | reprends | reprendre | relance | lance | lancer | redemarre la lecture
pause : pause | paused | hold | on hold || en pause | pause | mets en pause
stop : stop | stop playing | end | halt | stop them | stop it | stop that || arrete | arreter | stoppe | stopper |
 stop | arretes | stoppes | fais taire
next : next | move to the next | proceed to the next | skip | skip this | i don t like this | i don t like this one |
 i hate this |
 something else || suivante | suivant | prochaine | prochain |
 j aime pas | je n aime pas | j aime pas cette | passe a la suite | passe a la suivante | change de | zappe
next music : next episode | episode suivant | prochain episode | skip this one | skip that one | skip it | skip that |
 skip to the next | skip to the next one |
 next one | change the song | change this song | play the next one | next one along || passe celle la |
 passe celle ci | passe a une autre | passe a la prochaine | mets la suivante | mets en une autre | chanson d apres |
 morceau d apres | celle d apres | celui d apres
over : over
howto : how do i | how can i | how to | how would i || comment | comment je | comment on
previous : previous | last | one before | song before | go back to the previous | go back to the last
 || precedente | precedent | d avant | derniere | dernier
restart : restart | start over | from the start | from the beginning | from scratch | replay | start again |
 begin again |
 back to the start | to the beginning || depuis le debut | du debut | au debut | recommence | recommencer | rejoue |
 remets au debut | reprends au debut
forward : skip ahead | skip forward | go forward | fast forward | forward | jump ahead | jump forward | move forward |
 ahead || avance | avancer | avance rapide | en avant | plus loin
rewind : go back | rewind | skip back | jump back | move back | go backwards | backwards | wind back | go back to |
 back to || reviens | recule | reculer | en arriere | reviens en arriere | rembobine | retour en arriere | arriere
shuffle : shuffle | shuffle mode | random order | shuffled | in random order | mix up the songs | mix up the tracks |
 mix them up | mix it up | in a different order | in any order | shuffle everything |
 shuffle all | shuffle entire library | shuffle my library | shuffle my entire library |
 shuffle all my || mode aleatoire | aleatoire | lecture aleatoire |
 melange | dans le desordre | melange les chansons | melange les morceaux | dans n importe quel ordre
loop : on repeat | repeat | loop | on loop | in a loop | repeat mode | over and over || en boucle | repete | repeter |
 boucle |
 mode repetition
nowplaying : what s playing | what is playing | what song is this | what s this song | who sings this |
 who is singing | who s singing | who sings that | who sings this song | who is this singer |
 what am i listening to | name of this song | what song is playing | what music is this | who is this by |
 who s this by | what s the name of this song | what s that song | what track is this | who sings |
 what s this song called | what s that song called | what is this song called | what is that song called |
 what s the song called | who sung this | who sang this | who sang that | who sang this song |
 who sung this song | who s this singing | who is this singing | which song is this || c est quoi cette chanson |
 c est quoi cette musique | qui chante | qui chante ca | qui a chante ca | qui a chante cette chanson |
 c est qui qui chante | quel est le titre de cette chanson |
 c est quoi comme musique | c est quoi le titre | comment s appelle cette chanson | j ecoute quoi |
 c est quoi ce morceau | c est qui le chanteur | qu est ce que j ecoute | quelle est cette chanson |
 qu est ce qui passe | elle s appelle comment cette chanson | il s appelle comment ce morceau |
 c est de qui cette chanson | c est qui qui chante la
bright : brightness | screen brightness | backlight | display brightness || luminosite | eclairage
bright up : brighter | brighten | too dark | i can t see anything | i can barely see | too dim |
 can t see the screen | i can hardly see | too dark to read | make it brighter || trop sombre | on voit rien |
 on n y voit rien | je vois rien | je ne vois rien | plus lumineux | plus clair | pas assez lumineux |
 j y vois rien | eclaire | eclaire un peu plus | eclaircis
bright down : too bright | dim | darker | dimmer | hurting my eyes | hurts my eyes | blinding | less bright |
 way too bright | dimmed | blinding me || trop lumineux | trop clair | ca me fait mal aux yeux |
 me fait mal aux yeux | mal aux yeux | moins lumineux | plus sombre | assombris | ca m eblouit | trop de lumiere |
 m aveugle | aveuglant | ca m aveugle
bright up : so dim | is dim | very dim | really dim | so dark | very dark | really dark | gone dark | gone dim ||
 si sombre | tres sombre
bright down : so bright | very bright | really bright || si lumineux | si clair | tres lumineux
howbright : how bright || quelle luminosite
howloud : how loud || a combien est
screen : screen | display | monitor | screens | monitors | displays || ecran | ecrans | affichage | moniteur
notpc : not the computer | not the pc | not the laptop | but not the computer | but not the pc |
 leave the computer on | but leave the computer running | leave the computer running | but leave the pc running |
 leave the pc running | keep the computer running | but keep the computer running | but keep the computer on |
 but leave the computer on | but leave the laptop on | leave the laptop on | not the whole computer || pas l ordi |
 pas le pc | pas l ordinateur | mais pas l ordi | mais pas l ordinateur | mais pas le pc |
 mais laisse l ordi allume | laisse l ordi allume | mais laisse le pc allume | laisse tourner l ordi |
 mais laisse tourner l ordi | sans eteindre l ordi | sans eteindre le pc
warm : warm | warmer || plus chaud | chaud
nightlight : night light | blue light | blue light filter | night shift | nightlight | warm colours |
 warm colors | warmer colours | warmer colors | warm colour | warm color | warm yellowish colour |
 warm yellowish color | yellowish |
 warm light | easier on the eyes | easier on my eyes || eclairage nocturne | lumiere bleue |
 filtre de lumiere bleue | filtre anti lumiere bleue | filtre lumiere bleue | lumiere nocturne | ecran plus chaud |
 teinte chaude | couleurs chaudes | plus jaune
dark : dark mode | dark | black mode | night mode | everything dark | everything black | dark theme | black theme |
 dark colours | dark colors || mode sombre | sombre | mode nuit | mode noir | tout en noir | tout noir |
 theme sombre | theme noir
itsdark : it s dark | it s so dark | it s very dark | it s really dark | it s pretty dark | it s quite dark ||
 c est sombre |
 c est tres sombre | c est vraiment sombre | c est assez sombre
light : light mode | everything light | windows light | back to light | go light | light colours | light colors |
 bright mode | white mode | light theme | white theme | bright theme || mode clair |
 mode jour | clair | theme clair | theme blanc
textsize : everything is too small | text is too small | text bigger everywhere | text larger everywhere |
 everything bigger | everything larger | text is tiny | everything is tiny | too small to read |
 bigger text everywhere | letters are too small | change the text size | change text size | writing is too small |
 everything is so small | writing s too small | writing is tiny | text s too small | letters are tiny |
 words are too small | font is too small | everything s too small || tout est trop petit |
 agrandis le texte partout | texte est trop petit | texte plus gros partout | tout plus gros |
 c est ecrit trop petit | ecritures sont trop petites | tout est minuscule | agrandis tout | taille du texte |
 textes sont trop petits | change la taille du texte | ecrit trop petit | c est ecrit tout petit | ecrit tout petit |
 c est trop petit partout | lettres sont trop petites
pointer : mouse pointer is too small | losing the cursor | can t find my cursor | cursor bigger | pointer bigger |
 mouse pointer bigger | cursor is too small | i keep losing the cursor | i can t find the mouse | i lost my cursor |
 i keep losing the mouse | bigger cursor | pointer is too small | i can t see the mouse pointer | mouse cursor bigger
 || curseur est trop petit | je perds tout le temps la souris | je perds la souris | curseur plus gros |
 pointeur plus gros |
 je trouve plus la souris | agrandis le curseur | agrandis le pointeur | pointeur est trop petit |
 je perds le curseur |
 je ne trouve plus le curseur | je vois plus la souris
backdrop : background
wallpaper : wallpaper | desktop background | background picture | desktop wallpaper | picture behind my icons |
 picture behind the icons | picture on my desktop | picture on the desktop | desktop picture | background image |
 desktop image || fond d ecran | arriere plan du bureau | papier peint | image en fond d ecran | image de fond |
 image du bureau | photo en fond d ecran | image derriere les icones
change : change | new | different | another || change | changer | nouveau | nouvelle | autre | modifie
shot : screenshot | screen shot | screenshots | screen capture | screengrab | screen grab | print screen |
 screencap | picture of the screen | picture of my screen | photo of the screen | capture my screen |
 capture the screen | capture screen | capture the whole screen || capture d ecran | captures d ecran | capture |
 captures | copie d ecran | l ecran en photo | impression d ecran | screenshot | capture l ecran | capturer l ecran |
 capture mon ecran | photo de l ecran | prendre en photo | prends en photo | photo d ecran
take : take | grab | capture | do | save | snap || prends | prendre | fais | capturer | capture | prenez
part : part | area | region | section | piece | part of the screen | area of the screen | a selection | portion |
 just a part | small part | small piece | little bit of the screen | little piece | corner || bout | partie | zone |
 bout de l ecran | partie de l ecran | zone de l ecran | morceau de l ecran | selection | petit bout |
 petite partie | petit bout de l ecran | petite partie de l ecran | petit morceau de l ecran | coin de l ecran
window : window | active window | window in front || fenetre | fenetre qui est devant | fenetre de devant |
 fenetre au premier plan | fenetre actuelle
folder : folder | go | saved | kept | stored | end up || dossier | rangees | enregistrees | enregistre | vont
open : open | show me | view | see || ouvre | ouvrir | montre moi | montre | voir | ouvre moi
earlier : earlier | before | previously || tout a l heure | avant
record screen : record what i m doing | film what i m doing || filme ce que je fais | enregistre ce que je fais
record : record | film | recording | start recording | video of || enregistre | filme | enregistrer | filmer |
 en video | video de
lock : lock | lock up || verrouille | verrouiller | verrouilles
lock pc : bloque l ordinateur | bloque l ordi | bloque le pc | bloque le portable | bloque la session |
 bloque ma session | bloque mon pc | bloque mon ordi | bloque mon ordinateur | bloquer l ordinateur |
 bloquer l ordi | bloquer le pc | bloquer la session
lock screen : bloque l ecran | bloque mon ecran
pc : computer | pc | laptop | machine | notebook | system | windows pc || ordi | ordinateur | pc |
 ordinateur portable | pc portable | machine |
 session
sleep pc : sleep mode | go to sleep mode | on standby | standby mode | hibernate || mode veille | en mode veille
sleep : sleep | go to sleep | to sleep | standby || en veille | mise en veille | veille
reboot : reboot | rebooting | reboot please || redemarre | redemarrer | redemarres | redemarrage | reboote
shut : shut down | shutdown | power off | power down | shutting down | shut | i m done for the day |
 turn everything off | power the pc down | power the computer down | power the laptop down | power it down |
 power everything down | shut the pc down for me || extinction | arret | eteins tout | j ai fini pour aujourd hui |
 eteindre completement
cancel : cancel | abort | don t | do not | never mind the | call off || annule | annuler | annules | n | ne
cancel shut : don t turn it off | don t shut down | don t switch it off | don t turn off | don t shut it down |
 don t turn off the computer | don t restart || l eteins pas | n eteins pas | l eteins pas finalement |
 ne l eteins pas |
 l eteint pas | ne redemarre pas
signout : sign me out | sign out | log off | log out | log me out | log me off | sign off
 || deconnecte moi | ferme ma session | fermer ma session | ferme la session | deconnexion | me deconnecter
awake : awake | stay awake | keep awake | don t let it go to sleep | don t let it sleep | don t go to sleep |
 don t sleep | don t let the screen turn off | don t let the computer sleep | stop it from sleeping |
 stop the screen from turning off | don t let the computer go to sleep | don t let it turn off |
 stop going to sleep | don t let the screen go off | prevent sleep | don t fall asleep || eveille | reste allume |
 empeche la mise en veille | faut pas qu il se mette en veille | ne te mets pas en veille |
 ne pas se mettre en veille | l empeche pas de | empeche l ordi de se mettre en veille |
 ne mets pas l ordi en veille | qu il se mette pas en veille | empeche le de se mettre en veille |
 ne pas mettre en veille | qu il ne se mette pas en veille | se mette pas en veille | se mettre pas en veille |
 l ordi se mette pas en veille | se met pas en veille | reste reveille
keep : keep | leave || garde | garder | laisse
maysleep : you can sleep again | let the computer sleep again | let it sleep again |
 allow the screen to turn off again |
 let the screen turn off again | you can go to sleep again | allow sleep again | let the pc sleep again |
 you don t have to stay awake || tu peux te remettre en veille | laisse l ordi se mettre en veille |
 tu peux de nouveau te mettre en veille | laisse le se mettre en veille
saver : battery saver | battery saving | power saving | power saver | energy saver | save battery | save my battery |
 save the battery | low power | make the battery last | make my battery last | make the battery last longer |
 make my battery last longer | save some battery | save power | save energy || economiseur de batterie |
 economise la batterie | economie d energie | economiseur d energie | economiser la batterie |
 economise ma batterie | economie de batterie | fais durer la batterie | faire durer la batterie |
 tenir la batterie | faire tenir la batterie
wifi : wifi | wi fi | wireless | wlan | wife i | why fi || wifi | wi fi | reseau wifi | reseau sans fil
network : network | networks | wifi network | wifi networks | wi fi networks | wi fi network | connection
 || reseau | reseaux | reseaux wifi | reseau wifi | reseaux wi fi | connexion
available : available | nearby | around | in range | waiting | pending | waiting for me | to install || disponibles |
 disponible | autour | en attente | a installer | ici
connected : connected | connected to | am i on | hooked up | online | am i online | do i have internet
 || connecte | connectee | suis je connecte | je suis connecte | en ligne | j ai internet | est ce que j ai internet
internet : internet | internet connection | web connection | web | web pages | websites || internet |
 connexion internet | connexion | sites internet | sites web | pages web
internet broken : no internet | i have no internet | don t have internet | i don t have internet |
 i can t get online | why is my connection so slow | connection is slow | no connection | there s no internet |
 there is no internet | web pages won t load | pages won t load | pages don t load | pages aren t loading |
 web pages don t load | none of my web pages will load | none of my web pages load | none of the pages load |
 nothing loads | nothing will load | websites won t load | websites don t load | web pages aren t loading |
 internet s down | wifi s down || plus internet | j ai plus internet | je n ai plus internet | pas d internet |
 j ai pas internet | plus de connexion | y a plus internet | plus de wifi | plus de reseau | je n ai pas internet |
 y a pas internet | pages s ouvrent pas | pages ne s ouvrent pas | pages chargent pas | pages ne chargent pas |
 sites ne s ouvrent plus | sites s ouvrent plus | sites s ouvrent pas | rien ne charge | rien charge
broken : isn t working | is not working | not working | doesn t work | stopped working | is down | won t work |
 is broken | is dead | keeps dropping | is out | is so slow | is slow | is very slow | is really slow | so slow |
 can t connect | isn t connecting | won t connect | crawling | is crawling | keeps cutting out | keeps cutting off |
 cuts out | keeps going down | acting up || marche plus | ne marche plus | marche pas | ne marche pas |
 fonctionne plus | ne fonctionne plus | rame | ca rame | coupee | est coupe | ne fonctionne pas | est lent |
 est lente | deconne | saute tout le temps | coupe tout le temps | mettent un temps fou a s ouvrir |
 mettent un temps fou | met un temps fou | met des plombes
bluetooth : bluetooth | blue tooth || bluetooth
pair : pair | connect | add | hook up | link | won t connect | pairing | connecting | hook them up | hook it up |
 connect them | connect it | pair them | pair it || associe | connecte | ajoute | jumelle | appaire | associer |
 connecter | ajouter | se connectent pas | ne se connectent pas | se connecte pas | ne se connecte pas |
 connecte les | jumeler | appairer | connecte le | relier
device : mouse | keyboard | device | bluetooth device | bluetooth speaker | controller | phone to bluetooth | gadget
 || souris | clavier | appareil | appareil bluetooth | peripherique | peripherique bluetooth | manette |
 enceinte bluetooth
airplane : airplane mode | flight mode | aeroplane mode | plane mode | put the laptop in flight mode |
 flight safe mode || mode avion | mode vol
hotspot : hotspot | hot spot | mobile hotspot | wifi hotspot | internet sharing | tethering
 || partage de connexion | point d acces | point d acces mobile | partage connexion
share : share | sharing || partage | partager
phone : phone | tablet || telephone | tablette | portable
battery : battery | battery level | battery life | battery percentage | charge | battery left |
 is my laptop charging |
 is it charging | do i need to plug it in | should i plug it in | do i need to charge | is my computer charging |
 am i plugged in | is the battery charging || batterie | niveau de batterie | autonomie | faut que je le branche |
 il faut le brancher | faut il le brancher | ca charge | est ce que ca charge | il charge | dois je le brancher
disk : disk | drive | hard drive | hard disk | disk space | storage | free space | storage space | ssd |
 drive space | space | free disk space | room | room left || disque | disque dur | place | espace | espace disque |
 stockage | espace libre | place sur le disque | place libre | place libre sur mon disque
full : full | how full | almost full || plein | rempli | presque plein
slow : slow | why is my computer so slow | why is my computer slow | why is it so slow | running slow |
 slowing down | so slow | lagging | why is my pc so slow | why is my laptop so slow | why is this so slow |
 freezing | sluggish | what is slowing down | what s slowing down | acting up | very slow | really slow |
 taking so long | crawling | dragging || pourquoi mon ordi rame | rame | est lent | si lent | lent | ca rame |
 trop lent | pourquoi il rame | tres lent | pourquoi c est lent | pourquoi c est si lent | pourquoi mon pc rame |
 rame autant | qu est ce qui ralentit | ralentit | fait ramer | fait ramer mon ordi | ramer | traine | lente
memory : memory | ram | cpu | processor | using all | taking up || memoire | ram | processeur | prend toute |
 prend le plus de | utilise toute
using : using | using all | taking | eating | taking up | eating up | hogging | uses | uses the most | using the most
 || prend | utilise | bouffe | prend toute | consomme | utilise toute | occupe
ip : ip address | ip | address on the network | computer s address on the network | ip address of
 || adresse ip | ip | adresse de ce pc sur le reseau | adresse sur le reseau | adresse de mon pc | adresse de l ordi
specs : specs | specifications | how much ram do i have | how much memory do i have | what processor do i have |
 what cpu do i have | what kind of computer is this | what computer is this | what computer do i have |
 configuration | how much ram does this computer have | how much ram | system information | system info |
 processor and the memory and all that | processor and memory and all that || configuration | j ai combien de ram |
 combien de ram | quel processeur j ai | caracteristiques | config | combien de memoire vive | j ai quoi comme pc |
 c est quoi comme ordinateur | j ai combien de memoire | j ai quel processeur | ce qu il a dans le ventre |
 dans le ventre
version : which version of windows | what version of windows | windows version | version of windows |
 what windows is this | which windows | what windows do i have | which windows version || version de windows |
 quelle version de windows | quelle version windows | j ai quel windows | quel windows | quelle version windows ai je
updates : updates | am i up to date | up to date | is my computer up to date | update windows | check for updates |
 windows update | windows updates | is windows up to date | windows up to date | update my computer |
 update the computer
 || mises a jour | mise a jour | je suis a jour | a jour | est ce que je suis a jour | windows est a jour |
 mon pc est a jour | mets windows a jour | mets a jour windows | mets a jour l ordi | mon ordi est a jour
uptime : uptime | how long has the pc been on | how long has the computer been on | when did i last restart |
 how long has this been running | how long has my computer been on | how long has it been on |
 since the last restart |
 how long has the computer been running | when did i last reboot | when was the last restart |
 how long has this pc been on | when did the computer last restart | how long has my laptop been on |
 how long have you been running || ca fait combien de temps que le pc est allume |
 depuis combien de temps le pc est allume | j ai redemarre quand la derniere fois | quand est ce que j ai redemarre |
 c est quand la derniere fois que j ai redemarre | depuis quand le pc est allume | dernier redemarrage |
 depuis combien de temps l ordi est allume | ca fait combien de temps que l ordi est allume
camera : camera | webcam || camera | webcam
something : something | anything | someone | anyone | which program | what program | what app | an app
 || quelque chose | un truc | truc | quelqu un | qui | quel programme | une appli
clip : clipboard | what i copied | what i just copied | the thing i copied | the text i copied | what did i copy |
 what have i copied | i copied last | i just copied | i copied | i copied just now | i copied earlier ||
 presse papiers | presse papier | ce que j ai copie | ce que je viens de copier | j ai copie quoi |
 ce qui est copie | qu est ce que j ai copie | j ai copie | je viens de copier
history : history || historique
clear : clear | empty | wipe | delete | erase | flush | clear out | wipe it off | wipe it off the | clean out ||
 vide | vider | vides | efface | effacer | supprime | nettoie | vide moi
bin : recycle bin | trash | bin | rubbish | trash can | recycling bin | garbage | rubbish bin |
 recycling || corbeille |
 poubelle | poubelles
takeout : take out | take out the || sors | sortir
restore : i deleted something by accident | get back the file i deleted | file i deleted | restore the deleted file |
 undelete | i accidentally deleted a file | i deleted a file by mistake | i deleted a file by accident |
 recover the file i deleted | get my deleted file back | recover deleted files | recover a deleted file |
 restore deleted files | get back what i deleted | bring back the file i deleted | i deleted the wrong file
 || j ai supprime un truc sans faire expres | fichier que j ai supprime | j ai supprime un fichier par erreur |
 recupere le fichier supprime | recupere ce que j ai supprime | j ai efface un fichier par erreur |
 j ai efface un truc sans faire expres | restaure le fichier supprime | fichier supprime |
 j ai supprime le mauvais fichier
recover : get back | recover | bring back | restore | get it back | get it back out | get it back out of |
 get it out of | fish it out of | bring it back || recupere | recuperer | restaure | ressortir | ressors |
 ressors le | recupere le | le recuperer | le ressortir | recuperes
freeup : free up some space | free up space | clean up my computer | clean up my pc | clean up the disk |
 make some space | free up disk space | make room on my disk | clean up my laptop | clean up my hard drive |
 clean up the computer | free some space | make some room | free up some disk space | free up storage |
 delete temporary files | need more space | i need more space | tidy up my disk || libere de la place |
 libere de l espace | fais le menage sur mon ordi | fais de la place | nettoie mon ordi | fais le menage |
 nettoie mon pc | nettoie le disque | nettoie l ordinateur | libere de l espace disque |
 faire de la place sur le disque | libere de la place sur le disque | supprime les fichiers temporaires | menage |
 un peu de menage | fais un peu de menage | faire du menage | j ai plus de place | plus de place
notif : notifications | notification | notification sounds | all these notifications | all notifications | popups ||
 notifications | toutes ces notifications | toutes les notifications | notifs
quiet : do not disturb | i need to concentrate | i need to focus | focus mode |
 don t disturb me | no notifications | no more notifications | quiet mode | no interruptions |
 stop all these notifications | stop bothering me with notifications | focus session |
 notifications keep popping up | notifications from popping up || ne pas deranger |
 faut que je me concentre | il faut que je me concentre | mode concentration | j ai besoin de me concentrer |
 je veux pas etre derange |
 je ne veux pas etre derange | me deranger | me derange pas | plus de notifications | plus voir de notifications |
 plus de notif | voir de notifications
desktop : desktop | the desktop || bureau
go : go to | take me to | show | clear || va sur | retourne sur | affiche | montre
minimize : minimize | minimise | hide | shrink || reduis | reduire | minimise | cache | masque
windows : windows | all windows | everything | all the windows | all my windows | all open windows |
 all of my windows |
 every window || tout | toutes les fenetres | fenetres | toutes mes fenetres | toutes ces fenetres
cleardesk : clear the screen | clear my screen | get everything out of the way | everything out of the way |
 clear everything away || degage l ecran | degage tout | pousse tout
restorewin : bring back | restore | get back | reopen | show again | bring | un minimize | unminimize || remets |
 rouvre | restaure | reaffiche | ramene | rouvre moi | rouvrir
help : what can you do | help | what can i say | help me | what can you do for me | what can i ask you |
 what can i ask | what are you able to do | what do you do | how can you help me | what else can you do |
 how do you work | i need help | what are you capable of | what kind of things can i ask you |
 what kind of things can you do | what sort of things can you do | what sort of things can i ask you |
 what kind of things can i ask | what can i ask you to do | what can i ask you for || tu sais faire quoi | aide moi |
 qu est ce que je peux te demander | aide | que sais tu faire | que peux tu faire | qu est ce que tu sais faire |
 tu peux faire quoi | comment tu marches | qu est ce que tu peux faire | a l aide | qu est ce que je peux dire |
 je peux te demander quoi | a quoi tu sers | je peux te demander quoi comme trucs |
 qu est ce que je peux te demander de faire | tu peux m aider a quoi | t es capable de quoi | tu es capable de quoi
didwhat : what did you just do | what have you changed | what did you do | what have you done | what did you change |
 what happened | what just happened | what was that | what have you just done || tu viens de faire quoi |
 t as change quoi |
 tu as change quoi |
 qu est ce que tu viens de faire | qu est ce que tu as fait | t as fait quoi | tu as fait quoi | qu as tu fait
happened elsewhere : what happened with | what happened to | what happened in | what happened at | what happened on
undo : undo that | undo it | put it back how it was | change it back | put it back | that s not what i wanted |
 take that back | put it back the way it was | go back to how it was | turn it back | switch it back | set it back |
 revert that | undo | undo what you just did | as it was before | back to how it was | how it was | way it was |
 put that back | put that back how it was | put that back the way it was | put that setting back |
 how it was before | like it was | like it was before || annule ca | remets comme avant |
 c est pas ce que je voulais | remets comme c etait | ce n est pas ce que je voulais | annule |
 reviens en arriere sur ca | annule ce que tu viens de faire | comme avant | remets ca comme avant | comme il etait |
 comme il etait avant | comme elle etait | comme elle etait avant | comme c etait avant | comme c etait
there : are you there | can you hear me | are you listening | are you still there | hello are you there | you there |
 do you hear me | are you awake || tu es la | tu m entends | t es la | est ce que tu m entends | tu m ecoutes |
 es tu la | vous m entendez | tu es toujours la
joke : tell me a joke | make me laugh | a joke | tell a joke | tell me something funny | say something funny |
 do you know a joke | know any jokes | tell me another joke | another joke | tell us a joke | tell me a quick joke |
 got any jokes | tell me a good joke || raconte moi une blague | fais moi rire | une blague | raconte une blague |
 dis moi une blague | raconte moi un truc drole | t as une blague | encore une blague | une autre blague |
 tu connais une blague | raconte moi une petite blague | une petite blague | raconte nous une blague |
 une bonne blague | joke | jokes | blague | blagues
wit : funny | good | another | new | short | hear | know | got | tell us | say | connais | connaitre | raconte |
 raconte moi | raconte nous | entendre | drole | bonne | petite | autre | nouvelle | courte | sors moi
serious : it s a joke | this is a joke | what a joke | c est une blague | quelle blague | no joke | not a joke |
 sans blague
coin : flip a coin | toss a coin | heads or tails | flip a coin for me | coin flip | you flip it | you flip |
 flip one for me || pile ou face | lance une piece | tire a pile ou face | joue a pile ou face | tire au sort |
 c est toi qui lances
dice : roll a dice | roll the dice | roll a die | throw a dice | throw the dice | roll a d6 | roll one |
 roll one for us | roll one for me || lance un de | lance le de | lance les des | jette un de |
 lance un de a six faces | lances le de | lance le de pour moi | tire un de
pick : pick a number between | choose a number between | pick a random number between | random number between |
 give me a number between | give me a random number between | random number from | pick a number from
 || choisis un nombre entre | donne moi un nombre entre | tire un nombre entre | un nombre au hasard entre |
 donne moi un nombre au hasard entre | choisis un nombre au hasard entre | un nombre entre | choisis un chiffre entre
between : and || et
thanks : thanks | thank you | good job | well done | nice work | thank you so much | thanks a lot | many thanks |
 cheers | great job | thank you very much | perfect | great | awesome | you re the best | nice one | excellent |
 brilliant | nice | good work | cool | much appreciated | lovely | that s great | that s perfect | that s lovely |
 wonderful | you re a star | you re a legend | you re a lifesaver | you re brilliant | thanks you re the best ||
 merci | c est parfait | parfait | merci beaucoup | bien joue | super | bravo | genial | nickel | merci bien |
 bon travail | top | excellent | c est super | beau travail | cimer | merci a toi | c est gentil |
 merci c est gentil | t es un chef | t es un amour | t es un ange | t es le meilleur | t es la meilleure |
 t es genial | tu es genial | t es au top | tu geres | t es super
hello : good morning | hello | hi | good evening | good afternoon | hi there | hello there | hey there | howdy |
 good day | morning | good morning to you || bonjour | salut | bonsoir | coucou | hello | bonjour a toi |
 bonjour toi | salut toi | coucou toi | re
howareyou : how are you | how are you doing | how s it going | how do you do | what s up | how are things |
 how are you today | you ok | are you ok | how is it going | how are you keeping | how are you keeping today |
 how have you been | how are you feeling || ca va | comment vas tu | comment ca va | tu vas bien | comment tu vas |
 ca roule | la forme | comment allez vous | quoi de neuf | et toi ca va | ca va toi | ca va aujourd hui |
 et toi ca va aujourd hui | ca va toi aujourd hui | tu vas bien aujourd hui | comment tu te sens | toi ca va |
 toi ca va aujourd hui
is off : is muted || est coupe | est coupee | est eteint | est eteinte | est desactive | est coupe la
previous music : song before | track before | song before this one | one before this one | one before this |
 song before that || chanson d avant | morceau d avant | celle d avant | celui d avant
bigger : bigger | larger | make it bigger | make it larger | make them bigger | make them larger | enlarge |
 blow it up || plus gros | plus grosse | plus grand | plus grande | agrandir | agrandis | grossir | grossis |
 agrandir les lettres | agrandis les lettres | agrandir le texte | grossir les lettres
arrow : mouse arrow | little mouse arrow | little arrow | mouse cursor | mouse pointer | cursor ||
 fleche de la souris | fleche | curseur | pointeur | petite fleche | curseur de la souris | pointeur de la souris
lost : keep losing | i keep losing | can t find | i can t find | can t see | i can t see | never find |
 i never find | always losing || retrouve jamais | je retrouve jamais | je ne retrouve jamais | je perds |
 je perds toujours | je trouve plus | je vois plus | je trouve jamais | je vois pas
notall : not the whole thing | not the whole screen | not everything | not all of it | not the rest |
 leave the rest out || pas tout l ecran | pas l ecran entier | pas tout | pas l ecran | pas le reste |
 pas le reste de l ecran
howlong : how long | how long has | how long s || depuis combien de temps | ca fait combien de temps que |
 ca fait longtemps que
deleted : i deleted | i threw away | i accidentally deleted | i binned | deleted | threw away |
 i accidentally threw away || j ai supprime | j ai jete | j ai efface | j ai mis a la poubelle
mistake : by mistake | by accident | accidentally || par erreur | sans faire expres | par accident | sans le vouloir
file : a file | file | files | document | folder || fichier | fichiers | document | dossier
junk : junk | clutter | crap | old stuff | useless files | temporary files || bazar | fichiers inutiles |
 fichiers temporaires
close : close || ferme | ferme moi | fermer
closethis : close this | close this thing || ferme ca | ferme moi ca
minimize window : put that window away | put this window away | put the window away | put this away for now |
 put this aside || mets ca de cote | mets cette fenetre de cote | mets la fenetre de cote | range cette fenetre
maximize : maximize | maximise | full size | to full size | as big as possible || agrandis | agrandir | maximise |
 en grand | en plein ecran | plein ecran
maximize window : make this window bigger | make the window bigger | make this window as big as it goes ||
 mets la en grand | mets la fenetre en grand | mets cette fenetre en grand
normalsize : normal size | to its normal size | back to its normal size | to normal size | back to normal ||
 a sa taille normale | taille normale | taille d avant | a sa taille d avant
leftside : on the left | to the left | to the left half | on the left half | on the left side | to the left side |
 left half || a gauche | sur la gauche | du cote gauche | sur la moitie gauche | moitie gauche
rightside : on the right | to the right | to the right half | on the right half | on the right side |
 to the right side | right half || a droite | sur la droite | du cote droit | sur la moitie droite | moitie droite
snap : snap | move | stick | dock || colle | deplace | cale | bouge
otherscreen : to the other screen | on the other screen | to my other screen | on my other screen |
 to the other monitor | on the other monitor | to my other monitor | on my other monitor | to the second screen |
 on the second screen | on my second screen | to my second screen | to the second monitor | on the second monitor ||
 sur l autre ecran | sur mon autre ecran | vers l autre ecran | a l autre ecran | sur le deuxieme ecran |
 sur le second ecran | sur mon deuxieme ecran
goback : go back to | back to | return to | switch back to || reviens | reviens a | reviens sur | retourne |
 retourne a | retourne sur
previouswin : previous window | last window | what i was on before | what i was on | the window before |
 window i had before | window i was on | window i was in | the one i was on before || fenetre d avant |
 fenetre precedente | ou j etais | la ou j etais | ce que je faisais avant | derniere fenetre
pageback : previous page | page before | back a page | go back a page | go back one page | back one page ||
 page precedente | page d avant | recule d une page | reviens d une page
pageforward : go forward a page | forward a page | go forward one page | go forward again | forward one page ||
 avance d une page | reavance d une page
reload : refresh | reload | load again | load it again | load this again | reload it || actualise | recharge |
 rafraichis | actualiser | recharger | rafraichir
page : page | web page | webpage | site | website || page | page web | site | site web
tab : tab | browser tab || onglet
new : new | another || nouvel | nouveau | autre
closed : i just closed | i closed | that i closed | that i just closed | just closed | closed |
 i closed by mistake || que je viens de fermer | que j ai ferme | que j ai ferme sans faire expres | ferme par erreur
bookmark : bookmark this page | bookmark this | bookmark this site | bookmark it | add this page to my favourites |
 add this page to my favorites | add this page to my bookmarks | add this site to my favourites |
 add this site to my favorites | add this to my favourites | add this to my favorites | add this to my bookmarks |
 save this site to my favourites | save this site to my favorites | save this page to my favourites |
 save this page to my favorites | save this page to my bookmarks || ajoute cette page aux favoris |
 ajoute cette page a mes favoris | ajoute ca aux favoris | ajoute ca a mes favoris | ajoute ce site aux favoris |
 ajoute ce site a mes favoris | mets cette page en favori | mets ce site en favori | mets ca en favori |
 garde ce site en favori | garde cette page en favori | enregistre cette page dans mes favoris
zoomin : zoom in | make this page bigger | make the page bigger | enlarge this page | enlarge the page || zoome |
 zoomer | agrandis la page | agrandis cette page | grossis la page | zoome sur la page
zoomout : zoom out | make this page smaller | make the page smaller || dezoome | dezoomer | retrecis la page |
 reduis la page | rapetisse la page
scrolldown : scroll down | go down the page | go down on the page | go down a bit on the page | page down | scroll ||
 descends | descendre | descends la page | descends dans la page | fais defiler | fais defiler vers le bas |
 defile vers le bas | fais defiler la page
scrollup : scroll up | page up | go up the page | go up on the page || remonte la page | remonte dans la page |
 fais defiler vers le haut | defile vers le haut
climb : || remonte | monte | remonter
pagetop : to the top of the page | top of the page | back to the top | to the top | go to the top |
 to the very top || tout en haut | en haut de la page | haut de la page | tout en haut de la page
pagebottom : to the bottom of the page | bottom of the page | to the bottom | go to the bottom |
 all the way to the bottom | to the very bottom | to the end of the page || tout en bas | en bas de la page |
 bas de la page | tout en bas de la page
copything : copy this | copy that | copy it | copy the selection | copy what i selected | copy the selected text ||
 copie ca | copie le | copie la selection | copie ce que j ai selectionne
selectall : select all | select everything | select all of it | select it all | highlight everything ||
 selectionne tout | tout selectionner | selectionne le tout
savething : save | save this | save it | save my work | save the file | save the document | save this file |
 save this document | save my changes | save what i ve done || enregistre | enregistre ca | enregistre le fichier |
 enregistre le document | enregistre ce document | enregistre mon travail | sauvegarde | sauvegarde ca |
 sauvegarde le fichier | sauvegarde le document | sauvegarde mon travail
printthing : print this | print this page | print the page | print it | print this document | print the document ||
 imprime | imprime ca | imprime la page | imprime cette page | imprime le document | imprime ce document
"""

# What makes up an action: the meanings that have to be there, "a/b" for either, and after "?" those that may be.
# "%" stands for a number, "~" for a length of time and "@" for a time of day; "$" allows the name of a program. An
# action ending in "?" is not certain, and one ending in "!" switches something off.
_RULES = """
volume_down : volume down ?even ?music ?ask ?is ?pc ?less ?% ?$ | music down | it down ?music | down $ ?% |
 less volume | max down volume
volume_up : volume up ?even ?music ?ask ?is ?pc ?more ?% ?$ ?on | music up | it up ?music | up $ ?% | more volume
volume_set : volume % ?on ?pc ?$ ?music ?output | volume max/min/half ?up ?down ?pc ?$ ?music ?on | music max |
 % volume $
volume_tell : volume ask/is/howloud ?up ?on ?off ?is ?% | howloud ?volume ?is ?music ?pc | volume ask mute
mute : mute ?volume ?pc ?music ?on ?output | off volume ?pc ?music ?output | mute $ ?volume | off volume $ |
 stop volume | stop off volume
unmute : unmute ?volume ?pc ?music ?output | volume on ?pc ?output | volume back ?on ?up | unmute $ ?volume |
 off mute ?volume
no_sound : nosound ?volume ?ask ?pc ?on ?is ?back ?music
sound_output : output volume ?through ?on ?play ?change ?music ?ask | output through ?on ?play ?music |
 output play ?on ?music | output ?on
mic_off : mic off/mute ?on
mic_on : mic on/unmute | mic back ?on
mic_tell : mic is/ask ?on ?off ?mute ?working ?is | mic on/mute is | mic is off ?ask
pause : music pause/stop ?off ?on ?~ ?@ | music off ?~ ?@ | pause ~ | pause it
pause? : pause
play : music play ?on | music back ?on ?play | music on | music unpause
play? : play
next : next music ?play ?ask ?change | next it | change music
previous : previous music ?play ?rewind ?ask ?it | previous rewind ?play | rewind music previous
restart_track : restart music ?play ?rewind | restart it ?play | restart back ?play ?it | music play back restart |
 music on over ?play
seek : forward ~ ?music | rewind ~ ?music ?back
seek? : forward ?music bit | forward music | rewind bit ?music
shuffle : shuffle ?music ?play ?on
shuffle! : shuffle off ?music
repeat_track : loop music ?play ?on | loop play ?on | loop on ?play | loop it ?play
repeat_track! : loop off ?music
what_plays : nowplaying ?music ?is ?ask ?play | ask music is/play ?nowplaying
dimmer : bright down ?even ?screen ?is ?pc ?less ?ask ?% | screen down | less bright ?screen | down bright min |
 bright down max
brighter : bright up ?even ?screen ?on ?is ?pc ?more ?% ?ask | screen up | more bright ?screen
brightness_set : bright % ?screen ?on ?pc | bright max/min/half ?screen ?up ?down ?pc | bright screen % |
 half bright screen
brightness_tell : bright ask/is/howbright ?screen ?is ?pc | howbright ?screen ?is ?pc | bright screen ask
night_light : nightlight ?dark ?on ?off ?screen ?back ?open | warm screen ?on ?back ?even
dark : dark ?on ?windows ?pc ?screen ?back ?change | light off ?screen ?windows
light : light ?on ?windows ?pc ?back ?change ?rewind | dark off ?windows ?pc ?screen ?stop
text_size : textsize ?screen ?is ?pc ?bigger
pointer : pointer ?is ?ask | arrow bigger ?lost ?screen | arrow lost ?bigger ?screen
wallpaper : wallpaper ?change ?pc ?screen | backdrop change ?desktop ?pc ?screen | wallpaper change ?screen
screen_off : screen off ?notpc ?pc ?stop | screen sleep ?notpc | screen off all
lock : lock ?pc ?screen ?it
sleep : sleep pc/it
sleep? : sleep
restart : reboot ?pc ?~ ?@ ?it | restart pc ?~ ?@ | play pc back | play pc
shut_down : shut ?pc ?~ ?@ ?windows ?down ?off ?all | off pc ?~ ?@ ?stop ?windows | off @ | stop pc
cancel_shutdown : cancel shut ?pc ?~ ?no ?@ | cancel reboot/restart ?pc | stop shut | cancel shut reboot
sign_out : signout ?pc ?windows
stay_awake : awake ?pc ?screen ?~ ?keep ?on ?@ ?no | keep screen on ?~ ?pc | keep pc on ?~ | keep pc sleep
may_sleep : maysleep ?pc ?screen
battery_saver : saver ?on ?off ?battery ?mode
wifi_off : wifi off ?network ?pc
wifi_on : wifi on ?network ?back ?pc | wifi back
wifi_list : network ask/is ?wifi available ?connected ?go | ask network ?is ?wifi ?open | network available ?wifi
network_tell : wifi ask/is/connected ?on ?off ?network ?connected ?is ?ask ?pc |
 connected ?internet ?is ?ask ?network ?pc ?wifi ?on | network ask connected ?is ?on ?wifi |
 internet is on/connected | internet ask is
no_internet : internet broken ?network ?ask ?is ?pc ?slow | wifi broken ?network ?ask ?is ?pc |
 network broken ?ask ?is ?slow | broken internet | network slow ?ask ?is ?internet | internet slow ?ask ?is
bluetooth_off : bluetooth off
bluetooth_on : bluetooth on | bluetooth back ?on
bluetooth_tell : bluetooth is/ask ?on ?off ?is ?connected
bluetooth_add : pair device/output ?change ?is ?ask ?bluetooth ?it ?phone ?no |
 pair bluetooth ?device ?change ?output ?phone | bluetooth broken ?ask | output broken | pair output bluetooth
airplane : airplane ?on ?off ?back
hotspot : hotspot ?on ?off ?wifi ?back ?phone | share internet/network/wifi ?phone ?internet ?pc
screenshot : shot ?take ?screen ?pc ?all
screenshot_area : shot part ?take ?screen ?notall | take part ?screen
screenshot_window : shot window ?take ?notall ?screen
last_screenshot : shot previous ?open ?ask ?go
screenshots_folder : shot ask ?go ?is ?folder ?pc | shot folder ?open ?ask ?is ?go
record_screen : record screen ?on ?pc | record ?on ?screen ask | record take screen
battery : battery ?howlong ?ask ?is ?have ?on ?pc ?% ?at ?full
disk : disk ask/is/full ?is ?have ?full ?pc ?ask ?free ?on ?memory | disk
load : slow ?pc ?ask ?is ?slow ?so ?broken ?using ?memory ?something | memory using ?ask ?is ?pc ?something |
 pc broken ?ask ?is | pc slow ask
address : ip ?ask ?is ?pc ?on ?network
about : specs ?something ?ask ?is ?pc ?memory | memory ask ?is ?have ?pc
version : version ?windows ?ask ?is ?pc ?have
updates : updates ?ask ?is ?pc ?on ?available
uptime : uptime ?ask ?is ?pc ?on | howlong pc on ?is ?ask
camera_use : camera using/is ?something ?on ?is ?ask ?off ?using
clipboard_tell : clip ?ask ?is ?on ?open
clipboard_clear : clip clear
clipboard_history : clip history ?ask ?open ?go | clip earlier ?ask ?open ?go
bin_empty : bin clear | bin takeout
bin_tell : bin ask ?is ?full ?on ?something ?have ?file | bin is full ?ask
bin_restore : restore ?recover ?back ?bin ?ask | deleted mistake ?file ?recover ?back ?bin ?no |
 recover bin ?file ?deleted ?mistake | recover deleted ?file
free_space : freeup ?disk ?pc ?clear ?full ?is ?junk ?more ?ask | clear junk ?disk ?pc ?full ?is
quiet : quiet ?on ?off ?back ?stop ?pause ?ask ?~ ?all | notif off/on/stop/pause/mute/back ?no ?~ ?all ?quiet
show_desktop : desktop go/ask ?it | minimize windows ?it | cleardesk | desktop minimize windows | go desktop
windows_back : windows restorewin/back ?window ?up | restorewin windows back
help : help
did_what : didwhat
undo : undo ?no ?back ?it
more : more/bit ?no ?up ?even | even ?more ?no
less : less ?no ?down
there : there ?hello
joke : joke ?wit ?ask ?have
coin : coin ?it
dice : dice
thanks : thanks ?no ?hello
hello : hello ?pc
how_are_you : howareyou ?hello
close_window : close window | off window | closethis window
close_this : closethis
minimize_window : minimize window
maximize_window : maximize window ?on
restore_window : window normalsize ?back | restorewin window
left_half : leftside ?window ?snap
right_half : rightside ?window ?snap
other_screen : otherscreen ?window ?snap
previous_window : previouswin ?goback ?go
page_back : pageback ?goback ?go
page_forward : pageforward
refresh : reload ?page ?it
new_tab : new tab ?open
close_tab : close tab | off tab | closethis tab
reopen_tab : restorewin tab ?closed ?back | back tab ?closed
next_tab : next tab
previous_tab : previous tab
bookmark : bookmark
zoom_in : zoomin
zoom_out : zoomout
scroll_down : scrolldown
scroll_up : scrollup
page_top : pagetop ?page ?go ?goback ?climb ?scrollup ?scrolldown
page_bottom : pagebottom ?page ?go ?goback ?scrolldown
copy : copything
select_all : selectall
save : savething
print : printthing
"""
# Words that a rule need not name, because they change how much, not what.
_EVERYWHERE = frozenset({"it", "bit", "lot", "back"})
# In "turn off the wifi and bluetooth" the second part has no verb of its own; these are handed on.
_CARRIED = frozenset({"on", "off", "up", "down", "max", "min", "half", "mute", "unmute", "back"})
_NAMED = frozenset({"volume_up", "volume_down", "volume_set", "mute", "unmute"})

_TOKEN = re.compile(r"[a-z]+|\d+(?:\.\d+)?|%|:")
_AND = re.compile(r"\s*(?:,\s*(?:and then|and|then|et puis|et|puis)?|\b(?:and then|and|then|et puis|et|puis)\b)\s+")
_JOINT = re.compile(
    r"\s*(?:[,;]|\.(?=\s))\s*(?:(?:and then|and|then|et puis|et|puis|ensuite)\b\s*)?|"
    r"\s+(?:and then|and|then|et puis|et|puis|ensuite)\s+",
    re.IGNORECASE,
)
_PERCENT = r"(?: ?%| percents?| per cent| pour cents?| pourcents?)"
_NUMBER = re.compile(
    r"(?:\b(?P<how>up to|down to|to|by|at|on|a|de|d|of) )?"
    rf"(?<![\d:])(?P<number>\d{{1,3}})(?![\d:]| ?h\b){_PERCENT}?"
)
_BETWEEN = re.compile(r"\b(\d{1,6}) (?:and|et|to|a) (\d{1,6})$")
_AT = re.compile(
    r"\b(?:at|a|by|vers) (?:\d{1,2}(?:(?: ?: ?| ?h ?)\d{2}| ?h(?:eures?)?(?: et (?:demie|quart))?)?(?: ?(?:am|pm))?"
    r"|noon|midnight|midi|minuit|half past \d{1,2}|quarter (?:past|to) \d{1,2})"
    r"(?: (?:tonight|this evening|in the evening|ce soir|du soir))?(?= |$)"
)
_TOMORROW = re.compile(
    r"\b(?:for )?(?:tomorrow|demain)(?: (?P<part>morning|afternoon|evening|night|matin|apres midi|soir))?\b"
)
# "At 5 tomorrow" is the afternoon, "at 7 tomorrow" the morning.
_EARLIEST_MORNING = 7
# "At 1 tonight" is in the night, "at 5 tonight" in the evening.
_FIRST_OF_THE_EVENING = 5
_TIME_WORD = re.compile(
    r"\d+(?:\.\d+)?|an?|une?|and|et|half|demie?|quarters?|quarts?|of|d|heures?|hours?|h|hrs?|minutes?|mins?|min|"
    r"seconds?|"
    r"secs?|"
    r"secondes?|s|m"
)
# Before a length of time: how long, and not when.
_FOR = frozenset({"for", "pendant", "durant", "pour"})
_UNIT = re.compile(r"heures?|hours?|h|hrs?|minutes?|mins?|min|seconds?|secs?|secondes?|demie?|half|quarters?|quarts?")
# "Hey, so did I ...": what may stand before a question.
_BEFORE_IT = (
    r"^(?:(?:hey|ok|okay|so|and|but|um|uh|er|well|please|sorry|wait|oh|hang on|hmm|tell me|do you know(?: if)?|"
    r"alors|et|mais|euh|dis|dis moi|au fait|attends|tiens|du coup)[ ,]+)*"
)
_ASKS_HOW_IT_IS = re.compile(
    _BEFORE_IT
    + r"(?:(?:did|does|didn t|doesn t|was|were|wasn t|weren t|has|had|hasn t|am i)\b|have (?:i|we|you|they)\b|"
    r"(?:is|are|isn t|aren t) (?!there (?:a|any)\b|it (?:possible|ok|okay|alright)\b|you able\b)|"
    r"est ce qu(?:e|il|elle|on|ils|elles)? (?!(?:(?:tu|vous|on|je|il|elle|ca) )?(?:peu|pou|veu|voud|serait|"
    r"c est possible))|"
    r"(?:ai je|as tu|avez vous|a t (?:il|elle|on)|est il|est elle|sont ils|sont elles)\b)"
)
_ASKS_WHAT_TO_DO = re.compile(
    _BEFORE_IT + r"(?:will (?!you\b)|(?:do|don t) (?:i|we|they)\b|(?:should|must|shall) \w+|"
    r"when (?:did|was|were|will|is|does|do|has)\b|(?:faut il|dois je|doit on|devrais je|devrait on|quand)\b)"
)
_ASKS_WHY = re.compile(_BEFORE_IT + r"(?:why|how come|pourquoi|comment ca se fait)\b")
_HAS_MOVED = re.compile(
    r"\b(?:go|goes|went|gone|going|get|got|turned|turn|down|up|lowered|raised|reduced|increased|baiss\w*|mont\w*|"
    r"augment\w*|diminu\w*|descend\w*|remont\w*|coup\w*|chang\w*)\b"
)
_DONE = (
    r"(?:turned|switched|muted|unmuted|paused|resumed|locked|unlocked|restarted|rebooted|closed|opened|stopped|started|"
    r"dimmed|brightened|lowered|raised|reduced|increased|silenced|killed|disabled|enabled|disconnected|emptied|"
    r"cleared|changed|played|skipped|shut (?:it|the|my|down|off)|put (?:it|the|my)|cut (?:it|the|my))"
)
_FAIT = (
    r"(?:coupe|eteint|allume|rallume|active|reactive|desactive|baisse|monte|remonte|augmente|diminue|reduit|mis|remis|"
    r"ferme|verrouille|bloque|redemarre|arrete|change|enleve|relance|vide|deconnecte|descendu)e?s?"
)
_REPORTS = re.compile(
    _BEFORE_IT + r"(?:(?:i|we|you|he|she|it|they|somebody|someone) (?:(?:ve|have|has|had|just|already|also|only) )*"
    rf"{_DONE}\b|(?:j ai|on a|nous avons|tu as|t as|vous avez|il a|elle a|quelqu un a|ca a|(?:le|la|l|mon|ma) \w+ "
    rf"(?:a|s est)) (?:(?:deja|juste|encore|bien|tout|trop|un peu|vraiment) )*{_FAIT}\b)"
)
# "The wifi was turned off", "the screen just turned off", "le son vient d'être coupé" tell what happened by itself.
_TURNED = (
    r"(?:turned|switched|muted|unmuted|paused|resumed|locked|unlocked|restarted|rebooted|closed|stopped|dimmed|"
    r"brightened|lowered|raised|reduced|increased|silenced|killed|disabled|enabled|disconnected|emptied|changed|"
    r"skipped)"
)
_HAPPENED = re.compile(
    _BEFORE_IT + rf"(?!.*\b(?:please|s il (?:te|vous) plait|stp)\b)(?:(?:the|my|our) (?:\w+ ){{1,3}}?"
    rf"(?:(?:has|have|had|was|were|is|are|got|gets|been|being|s|just|already|suddenly|also) )*{_TURNED}\b|"
    r"(?:(?:le|la|les|mon|ma|mes|notre) |l )(?:\w+ ){1,3}?(?:a ete|ont ete|avait ete|vient d etre|s est|etait|est) "
    rf"(?:(?:deja|encore|juste|bien) )*{_FAIT}\b)"
)
# "I'm going to mute the sound", "on va couper le son": somebody does it themselves.
_TO_CHANGE = (
    r"(?:turn|switch|mute|unmute|pause|lock|unlock|restart|reboot|shut|close|stop|dim|lower|raise|reduce|increase|"
    r"disable|enable|disconnect|empty|change|skip|put|cut|kill)"
)
_FAIRE = (
    r"(?:couper|eteindre|allumer|rallumer|activer|reactiver|desactiver|baisser|monter|remonter|augmenter|diminuer|"
    r"reduire|mettre|remettre|fermer|verrouiller|bloquer|redemarrer|arreter|changer|enlever|relancer|vider|"
    r"deconnecter|descendre)"
)
_PLANS = re.compile(
    _BEFORE_IT + r"(?:(?:i|we|he|she|they|you) (?:will|ll|(?:m|am|re|are|s|is|was|were) (?:going to|gonna|about to)) "
    rf"(?:(?:just|now|probably|then|also|have to|go|and) )*{_TO_CHANGE}\b|"
    r"(?:je vais|on va|nous allons|il va|elle va|ils vont|j allais|on allait|je viens de|on vient de|je compte|"
    rf"je pense|on pense) (?:(?:juste|bientot|quand meme|sans doute|tout|le|la|les|l) )*{_FAIRE}\b)"
)
# "Stop muting the sound" wants the opposite of what its other words name.
_STOP_DOING = re.compile(
    _BEFORE_IT + r"(?:(?:please|just) )*(?:(?:stop|quit|avoid|no more) (?:turning|switching|muting|unmuting|pausing|"
    r"locking|restarting|rebooting|shutting|closing|dimming|lowering|raising|reducing|increasing|disabling|enabling|"
    r"changing|skipping|putting|cutting)\b|"
    r"(?:arrete[rz]?|evite[rz]?|cesse[rz]?) (?:de |d )(?:(?:me|m|nous|toujours|tout le temps|le|la|les|l) )*"
    rf"{_FAIRE}\b)"
)
_NO_ORDERS = (_REPORTS, _HAPPENED, _PLANS, _STOP_DOING)
# "Lock the computer in a bit", "baisse le son quand je pars": later, and nobody here can wait for it.
# "Zoom in a bit" is for now.
_IN_A_BIT = r"\b(?<!\bzoom )(?:in a (?:little )?(?:bit|while)|in a little|d ici (?:peu|quelques minutes|un moment))\b"
_LATER = re.compile(
    rf"^{_IN_A_BIT}|"
    # "Lock the computer, I'll be back in a bit" is for now.
    rf"^(?!.*\b(?:i|we|he|she|je|on|il|elle)\b(?! (?:want|need|would|d) )[^,]*{_IN_A_BIT}$).*{_IN_A_BIT}$|"
    r"[^,] (?:when|once|as soon as|quand|des que|une fois que|lorsque) "
    r"(?:i|we|he|she|they|you|the|my|it|je|on|il|elle|tu|le|la|les|l|mon|ma|mes|c|ca) [^,]+$"
)
_CLAUSES = re.compile(r"[,;!?]+|\.(?!\d)")
_EXCEPT = re.compile(r"\b(?:but|and|mais|et)? ?(?:not|pas|sauf|except) .+$")


@dataclass
class _Heard:
    """What one part of a request says: for each phrase its possible meanings, each of which is a set."""

    words: list[tuple[frozenset[str], ...]]
    french: bool
    number: int | None = None
    relative: bool | None = None
    seconds: float | None = None
    lasting: bool = False
    at: tuple[int, int, bool] | None = None
    days: int = 0
    unknown: tuple[str, ...] = ()

    @property
    def meanings(self) -> set[str]:
        """Return everything that the words can mean."""
        return {meaning for ways in self.words for way in ways for meaning in way}


def _joined(table: str) -> list[str]:
    """Return the rows of ``table``; a line that starts with a space goes on with the one before."""
    return re.sub(r"\n(?= (?!:))", "", table.strip("\n")).splitlines()


@functools.cache
def _lexicon() -> tuple[dict[tuple[str, ...], dict[str, tuple[frozenset[str], ...]]], int]:
    """Return what every phrase can mean in each language, and the length of the longest one."""
    found: dict[tuple[str, ...], dict[str, tuple[frozenset[str], ...]]] = {}
    for line in _joined(_WORDS):
        meant, _, said = line.partition(" : ") if not line.startswith(" : ") else ("", "", line[3:])
        english, _, french = said.partition("||")
        for code, phrases in (("en", english), ("fr", french)):
            for phrase in filter(None, (tuple(p.split()) for p in phrases.split("|"))):
                ways = found.setdefault(phrase, {})
                ways[code] = (*ways.get(code, ()), frozenset(meant.split()))
    return found, max(map(len, found))


@dataclass(frozen=True)
class _Rule:
    """The meanings that make up one action."""

    do: Do
    needs: tuple[frozenset[str], ...]
    may: frozenset[str]
    sure: bool
    off: bool

    @functools.cached_property
    def known(self) -> frozenset[str]:
        """Return every meaning that this rule has a place for."""
        return self.may.union(_EVERYWHERE, *self.needs)

    def read(self, words: Iterable[tuple[frozenset[str], ...]]) -> set[str] | None:
        """Return the meanings that ``words`` have for this rule, or ``None`` if one has no place or one is missing."""
        there: set[str] = set()
        for ways in words:
            fitting = [way for way in ways if way <= self.known]
            if not fitting:
                return None
            there.update(*fitting)
        return there if all(need & there for need in self.needs) else None


@functools.cache
def _rules() -> tuple[_Rule, ...]:
    found = []
    for line in _joined(_RULES):
        name, _, ways = line.partition(" : ")
        do = name.rstrip("?!")
        if do not in get_args(Do):
            raise ValueError(f"unknown action {do}")
        for way in ways.split(" | "):
            parts = way.split()
            needs = tuple(frozenset(part.split("/")) for part in parts if not part.startswith("?"))
            may = frozenset(part[1:] for part in parts if part.startswith("?"))
            found.append(_Rule(do, needs, may, not name.endswith("?"), name.endswith("!")))  # type: ignore[arg-type]
    # The rule that needs most says most; among equals the order above counts.
    return tuple(sorted(found, key=lambda rule: -len(rule.needs)))


def parts(text: str) -> list[str]:
    """Split "open Spotify and set the volume to 30" at the joints; the words stay as they were said."""
    return [part.strip(" ,.") for part in _JOINT.split(text.strip().rstrip(".!?")) if part.strip(" ,.")]


def changes(do: Do) -> bool:
    """Return whether ``do`` changes the computer, as opposed to telling something or opening a page."""
    return do not in _ONLY_TELLS


def is_no_order(text: str, do: Do) -> bool:
    """Return whether ``text`` only asks or reports, so that ``do`` must not be carried out for it.

    "Did I turn off the wifi?" has every word of the order "turn off the wifi". A complaint is one, though: "
    ""why is it so
    loud?" wants it quieter, while "why did the volume go down?" wants to know.

    Args:
        text: What was said.
        do: The action that its words seem to name.
    """
    if not changes(do):
        return False
    return _asks(text, do) or any(pattern.match(_plain(text).replace(",", " ")) for pattern in _NO_ORDERS)


def _asks(text: str, do: Do) -> bool:
    """Return whether ``text`` is a question that has the words of ``do``, and no complaint that ``do`` would help."""
    said = _plain(text).replace(",", " ")
    if _ASKS_WHY.match(said):
        return do not in {"volume_up", "volume_down", "brighter", "dimmer"} or bool(_HAS_MOVED.search(said))
    return bool(_ASKS_HOW_IT_IS.match(said) or _ASKS_WHAT_TO_DO.match(said))


def understand(text: str) -> tuple[Wish, ...] | None:
    """Return the everyday actions that ``text`` asks for, or ``None`` if any part of it asks for something else.

    A question about a thing that could be changed is answered: "did I turn off the wifi?" is "network_tell".

    Args:
        text: The whole request as it was said or typed, in English or French.
    """
    found = _understand(text)
    if found is None or not any(is_no_order(text, wish.do) for wish in found):
        return found
    if len(found) == 1 and found[0].do in _TELLS_ABOUT and _ASKS_HOW_IT_IS.match(_plain(text).replace(",", " ")):
        return (Wish(_TELLS_ABOUT[found[0].do], french=found[0].french),)
    return None


def _understand(text: str) -> tuple[Wish, ...] | None:
    if len(text) > MAX_CHARS:
        return None
    said = _plain(text)
    if not said:
        return None
    if whole := _one(said):
        return (whole,)
    parts = [part for part in _AND.split(said) if part.strip(" ,")]
    if not 2 <= len(parts) <= 5:
        return None
    heard = [_hear(part) for part in parts]
    wishes: list[Wish] = []
    for place, part in enumerate(heard):
        wish = _match(part) or _with_verb(part, heard[:place][::-1] + heard[place + 1 :])
        # Of several actions each has to be certain, also about the program it means.
        if wish is None or not wish.sure or wish.name:
            return None
        wishes.append(wish)
    return tuple(wishes)


# "The wifi keeps annoying me, switch it off": what "it" is was said just before.
_IT = re.compile(
    r"^(?P<about>.+?) (?:(?:please|can you|could you|just|so|then|tu peux|alors|donc|du coup|s il te plait) )*"
    r"(?P<verb>(?:turn|switch|shut|put|bring|tone) (?:it|that|them|this) (?:off|on|down|up|back on|back up)|"
    r"(?:eteins|coupe|desactive|active|allume|rallume|reactive|baisse|monte|remets|augmente|enleve|eteindre|couper|"
    r"baisser|"
    r"desactiver) (?:le|la|les|ca))(?: (?:please|now|again|for me|then|s il te plait|stp|maintenant))*$"
)
_TOPICS = frozenset({"wifi", "bluetooth", "volume", "music", "screen", "bright", "mic", "dark", "light"})


def about_it(text: str) -> tuple[Wish, ...] | None:
    """Understand "I don't need Bluetooth anymore, turn it off": one part names the thing, the other the action.

    Only a single thing of this computer counts. The rest of the first part can be anything that does not change the
    request, which :mod:`openskydive.asides` decides.
    """
    found = _IT.match(_plain(text).replace(",", " ").replace("  ", " ").replace("'", " "))
    if found is None or len(text) > MAX_CHARS or not asides.is_aside(found["about"]):
        return None
    lexicon, _ = _lexicon()
    tokens = found["about"].split()
    named = {topic for word in tokens for ways in lexicon.get((word,), {}).values() for way in ways for topic in way}
    topics = named & _TOPICS
    if topics == {"bright", "screen"}:
        # "The screen is too bright, turn it down" is about the light, "the screen is annoying, turn it off" is not.
        topics = {"screen"} if re.search(r"\b(?:off|eteins|coupe|eteindre|couper)\b", found["verb"]) else {"bright"}
    if len(topics) != 1:
        return None
    verb = _look_up(_TOKEN.findall(found["verb"]))
    words = [way for way in verb.words if any(meaning & _CARRIED for meaning in way)]
    if not words:
        words = [(frozenset({one}),) for one in verb.meanings & _CARRIED]
    wish = _match(replace(verb, words=[*words, (frozenset(topics),)]))
    return (wish,) if wish is not None and wish.sure and not (changes(wish.do) and _asks(text, wish.do)) else None


def meant(text: str, is_app: Callable[[str], object] = lambda _name: False) -> tuple[Wish, ...] | None:
    """Return what ``text`` asks for, also with an aside around the request; ``None`` if that is not clear.

    Args:
        text: The whole of what was said.
        is_app: Tells whether a name is a program. A request about anything else that has a name is not for this module.
    """

    def known(part: str) -> tuple[Wish, ...] | None:
        if folder := newfolder.understand(part):
            return (Wish("new_folder", french=folder.french, folder=folder),)
        found = understand(part)
        return found if found and all(not wish.name or is_app(wish.name) for wish in found) else None

    def clear(part: str) -> tuple[Wish, ...] | None:
        # "The heating is too high, turn it down": here "it" is something in the aside, not the sound.
        found = known(part)
        return None if found is None or any(wish.vague for wish in found) else found

    found = known(text) or about_it(text) or asides.core(text, clear) or asides.core(text, known, about_people=True)
    changed = {wish.do for wish in found or () if changes(wish.do)}
    if changed and (_LATER.search(_plain(text)) or changed & _only_told(text)):
        return None
    return found


def _only_told(text: str) -> set[Do]:
    """Return the actions that ``text`` names only to say that they happened, will be done, or must not be.

    An aside may hide that: without "we have already" the rest of "we have already turned off the wifi" is an order.
    """
    told: set[Do] = set()
    for clause in _CLAUSES.split(text):
        said = _plain(clause)
        if any(pattern.match(said) for pattern in _NO_ORDERS):
            named = _understand(clause) or asides.core(clause, _understand) or ()
            told |= {wish.do for wish in named}
    return told


def with_details(do: Do, text: str, *, longest_s: float) -> Wish | None:
    """Make the wish for an action that was recognised without the word table; the numbers still come from ``text``.

    Args:
        do: The action.
        text: The request.
        longest_s: A time up to this is only "a moment"; for a longer one, which the action would not keep, and for a
            time of day the answer is ``None``.
    """
    heard = _hear(_plain(text))
    said = heard.meanings
    size: Size = "lot" if "lot" in said else "bit" if "bit" in said else "some"
    wish = Wish(do, sure=False, french=heard.french, size=size)
    if do == "seek":
        if not {"forward", "rewind"} & said or {"forward", "rewind"} <= said:
            return None
        return replace(wish, seconds=(heard.seconds or SEEK_S) * (-1 if "rewind" in said else 1), size="some")
    if do == "stay_awake":
        return replace(wish, seconds=heard.seconds, at=heard.at, days=heard.days, lasting=heard.lasting)
    if heard.at is not None or (heard.seconds or 0) > longest_s:
        return None
    if do in {"volume_set", "brightness_set"}:
        number = heard.number if heard.number is not None else next(
            (value for word, value in (("half", 50), ("max", 100), ("min", 0)) if word in said), None
        )  # fmt: skip
        return None if number is None else replace(wish, number=number, size="some")
    return wish


def _with_verb(part: _Heard, others: Iterable[_Heard]) -> Wish | None:
    """Complete "bluetooth" in "turn off wifi and bluetooth" with the verb of the nearest other part."""
    for other in others:
        if (verb := other.meanings & _CARRIED) and not part.meanings & _CARRIED and part.meanings:
            return _match(replace(part, words=[*part.words, *((frozenset({one}),) for one in verb)]))
    return None


def _plain(text: str) -> str:
    """Return ``text`` in small letters, without accents and punctuation, with digits for numbers."""
    said = fold(text.replace("’", "'")).casefold()
    said = re.sub(r"(?<=\d),(?=\d)", ".", said)
    said = re.sub(r"^(?:(?:and|et|but|mais)\b[ ,]*)+", "", said)
    said = re.sub(r"[!?;\"“”«»()\-–—…'_/]+|\.(?!\d)|(?<!\d)\.", " ", said)
    said = " ".join(in_digits(" ".join(said.split())).replace(" ,", ",").split()).strip(" ,")
    said = asides.uncalled(said)
    # Numbers that are part of a name, and "like 30 seconds", would be read as amounts.
    said = re.sub(r"\bwindows 1[01] (?:or|ou) (?:windows )?1[01]\b", "which windows version", said)
    return re.sub(r"\b(?:like|genre|about|around|environ) (?=\d)", "", said)


def _one(said: str) -> Wish | None:
    if (span := _BETWEEN.search(said)) and "pick" in _hear(said[: span.start()]).meanings:
        low, high = sorted((int(span[1]), int(span[2])))
        return Wish("number", span=(low, high), french=_hear(said[: span.start()]).french)
    if wish := _match(_hear(said)):
        return wish
    # "Turn down Spotify but not the call": only the one that is named is touched anyway.
    named = _match(_hear(shorter)) if (shorter := _EXCEPT.sub("", said)) != said else None
    return named if named is not None and named.name else None


def _hear(said: str) -> _Heard:
    """Take numbers and times out of one part of a request and look up what the other words mean."""
    said = said.replace(",", " ")
    at, tomorrow = None, _TOMORROW.search(said)
    without_day = " ".join(_TOMORROW.sub(" ", said).split())
    if tomorrow and _AT.search(without_day):
        said = without_day
    else:
        tomorrow = None
    if found := _AT.search(said):
        clock = re.sub(r"(?<=\d) ?: ?(?=\d)", ":", re.sub(r"^by|^vers", "at", found[0]))
        if read := read_clock(clock):
            at = _tonight(read, found[0])
            # "volume at 30" is no time of day, and "at 11" is one only with a verb that can wait.
            if re.fullmatch(r"(?:at|a|by|vers) \d{1,2}", found[0]) and not _can_wait(said):
                at = None
            else:
                said = said[: found.start()] + " " + said[found.end() :]
    if tomorrow:
        at = _on_the_next_day(at, tomorrow["part"] or "")
        # Without a time of day the word stays, and nobody knows it: "tomorrow" must never be dropped.
        said = said if at else f"{said} tomorrow"
    said, seconds, lasting = _duration(said)
    number, relative, hint = None, None, ""
    found = _NUMBER.search(said)
    if found and int(found["number"]) <= 100:
        number, how = int(found["number"]), found["how"] or ""
        # "by 10" and "de 10" change by that much, "to 30" and "à 30" set it; without either it depends on the verb.
        relative = how in {"by", "de", "d"} or (None if how in {"", "on", "of"} else False)
        hint = "fr" if how in {"a", "de", "d"} else ""
        said = said[: found.start()] + " " + said[found.end() :]
    heard = _look_up(_TOKEN.findall(said), hint)
    if found and found["how"] == "at" and heard.meanings & {"up", "down"}:
        heard.unknown += ("at",)  # "turn the volume down at 5" is about a time, and "volume at 5" about a level
    heard.number, heard.relative, heard.seconds, heard.lasting, heard.at = number, relative, seconds, lasting, at
    heard.days = int(tomorrow is not None)
    return heard


def _tonight(at: tuple[int, int, bool], said: str) -> tuple[int, int, bool]:
    """Settle which half of the day is meant by "at 9 tonight"; the small hours are those of the coming night."""
    part = re.search(r"tonight|ce soir|evening|du soir", said)
    hour, minute, _ = at
    if part is None or hour > 12 or re.search(r"\d ?[ap]m\b|midnight|minuit", said):
        return at
    if hour == 12:
        return 0, minute, True
    small = part[0] in {"tonight", "ce soir"} and hour < _FIRST_OF_THE_EVENING
    return hour + 12 * (not small), minute, True


def _on_the_next_day(at: tuple[int, int, bool] | None, part: str) -> tuple[int, int, bool] | None:
    """Settle which half of the day is meant by "at 9 tomorrow"; ``None`` for midnight, which is between two days."""
    if at is None or at[0] == 0:
        return None
    hour, minute, settled = at
    if part in {"afternoon", "evening", "night", "apres midi", "soir"}:
        late = hour < 12
    else:
        late = not settled and not part and hour < _EARLIEST_MORNING
    return hour + 12 * late, minute, True


def _can_wait(said: str) -> bool:
    return bool(_look_up(_TOKEN.findall(said)).meanings & {"shut", "reboot", "restart", "pc"}) or bool(
        re.search(r"\b(?:off|eteins|arrete)\b", said)
    )


def _duration(said: str) -> tuple[str, float | None, bool]:
    """Take a length of time out of ``said``; return the rest, the seconds, and whether it is how long, not when."""
    words = said.split()
    for start, word in enumerate(words):
        if not _TIME_WORD.fullmatch(word):
            continue
        end = start
        while end < len(words) and _TIME_WORD.fullmatch(words[end]):
            end += 1
        while end > start:
            span = words[start:end]
            if any(_UNIT.fullmatch(part) for part in span) and (seconds := parse_duration(" ".join(span))):
                before = words[start - 1] if start else ""
                # "Hold the music a minute" and "for a sec" mean now, not in a minute.
                a_moment = re.fullmatch(r"(?:a|une) (?:secs?|seconds?|secondes?)", " ".join(span))
                if before in _FOR and a_moment:
                    return " ".join(words[: start - 1] + words[end:]), None, False
                if re.fullmatch(r"(?:an?|une?) (?:minutes?|mins?|secs?|seconds?|secondes?)", " ".join(span)) and (
                    before not in _FOR | {"in", "after", "dans", "apres", "de", "by"}
                ):
                    return " ".join(words[:start] + words[end:]), None, False
                known = before in _FOR | {"in", "after", "dans", "apres", "de", "by"}
                rest = words[: start - known] + words[end:]
                return " ".join(rest), seconds, before in _FOR
            end -= 1
    return " ".join(words), None, False


def _look_up(tokens: list[str], hint: str = "") -> _Heard:
    """Replace the longest known phrases by their meanings; ``hint`` is the language if the words do not tell."""
    lexicon, longest = _lexicon()
    entries: list[dict[str, tuple[frozenset[str], ...]]] = []
    unknown: list[str] = []
    counts = {"en": 0, "fr": 0}
    at = 0
    while at < len(tokens):
        for length in range(min(longest, len(tokens) - at), 0, -1):
            entry = lexicon.get(tuple(tokens[at : at + length]))
            if entry is not None:
                entries.append(entry)
                if len(entry) == 1:
                    counts[next(iter(entry))] += length
                at += length
                break
        else:
            unknown.append(tokens[at])
            at += 1
    # "On" is a switch in English and a pronoun in French; the words that only one language has decide.
    code = max(counts, key=lambda name: counts[name]) if counts["en"] != counts["fr"] else hint
    words = [entry.get(code) or tuple(way for ways in entry.values() for way in ways) for entry in entries]
    return _Heard(words, code == "fr", unknown=tuple(unknown))


def _match(heard: _Heard) -> Wish | None:
    """Return the wish whose rule accounts for everything that was heard."""
    signs = []
    if heard.number is not None:
        signs.append("%")
    if heard.seconds is not None:
        signs.append("~")
    if heard.at is not None:
        signs.append("@")
    if heard.unknown:
        if len(heard.unknown) > 3 or any(not word.isalpha() for word in heard.unknown):
            return None
        signs.append("$")
    words = [*heard.words, *((frozenset({sign}),) for sign in signs)]
    for rule in _rules():
        if (there := rule.read(words)) is not None:
            return _wish(rule, heard, there)
    return None


def _wish(rule: _Rule, heard: _Heard, there: set[str]) -> Wish | None:
    size: Size = "bit" if "bit" in there else "lot" if "lot" in there else "some"
    if rule.do in {"more", "less"} and there & {"up", "down"}:
        # "Monte un peu" alone is the sound, unless something else was changed a moment ago.
        do: Do = "volume_up" if "up" in there else "volume_down"
        return Wish(do, size=size, sure=rule.sure, vague=True, french=heard.french)
    if "even" in there and "volume" in there | {rule.do.partition("_")[0]}:
        size = "lot"
    do, number, relative, seconds = rule.do, heard.number, False, heard.seconds
    if do in {"volume_up", "volume_down", "brighter", "dimmer"} and number is not None:
        # "down to 30" sets it; "up 10" and "down by 10" change it.
        if heard.relative is False:
            do = "volume_set" if do.startswith("volume") else "brightness_set"
        else:
            relative = True
    elif do in {"volume_set", "brightness_set"} and number is None:
        number = 50 if "half" in there else 0 if there & {"min", "down"} else 100
    elif do == "volume_down" and "max" in there:
        do, number = "volume_set", 0
    if do == "seek":
        seconds = (seconds or SEEK_S) * (-1 if "rewind" in there else 1)
        size = "some"
    if do in {"volume_set", "brightness_set"}:
        size = "some"
    return Wish(
        do,
        number=number if do not in {"seek", "battery", "volume_tell"} else None,
        relative=relative,
        seconds=seconds,
        lasting=heard.lasting,
        at=heard.at,
        days=heard.days,
        size=size,
        name=" ".join(heard.unknown),
        off=rule.off,
        sure=rule.sure,
        vague=do in {"volume_up", "volume_down"} and "it" in there and not there & {"volume", "music", "$"},
        french=heard.french,
    )

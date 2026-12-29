"""What people ask of a computer every day is understood however it is said, and nothing else is taken for it."""

from __future__ import annotations

import pytest

from openskydive import wishes
from openskydive.wishes import Wish

# On the left what is meant, on the right how people say it. The words after the action are its details as ``brief``
# below writes them.
SAID = """
volume_down: Turn it down | It's too loud | My ears! | Baisse le son | C'est trop fort | Ça me casse les oreilles
volume_down: turn down the volume | turn the volume down please | could you lower the sound | quieter | less loud
volume_down: baisse le volume | moins fort | diminue le son s'il te plaît | tu peux baisser le son ?
volume_down: the music is too loud
volume_down bit: A bit quieter please | Un peu moins fort s'il te plaît | turn it down a little | baisse un peu le son
volume_down bit: turn the sound down a touch | baisse légèrement le volume | un tout petit peu moins fort
volume_down lot: turn it way down | much quieter | baisse beaucoup le son | a lot quieter please
volume_up: Turn it up | I can hardly hear it | Louder | Monte le son | J'entends pas bien | Plus fort | volume up
volume_up: turn the music up | augmente le volume | raise the volume | make it louder | hausse le son | crank it up
volume_up bit: Could you make it a little louder? | Tu peux mettre un peu plus fort ? | turn up the volume slightly
volume_up by10: turn the volume up by 10 | volume up 10 percent | monte le son de 10
volume_up by10: augmente le volume de dix pour cent
volume_down by20: lower the volume by 20 percent | baisse le son de 20 %
volume_set 30: Set the volume to 30 percent | Volume 30 | Mets le son à 30 pour cent | Volume à 30 | sound at thirty
volume_set 30: turn the volume down to 30 | baisse le son à 30 | set volume 30% | put the volume on 30
volume_set 50: Put the sound at half | Mets le volume à la moitié | set the volume to fifty percent
volume_set 50: volume at 50 percent
volume_set 100: Volume to the max | Full volume | Mets le son à fond | Volume au maximum
volume_set 100: turn the volume all the way up
volume_set 100: max volume | le son à fond | as loud as possible | crank the volume to the max
volume_tell: what's the volume | how loud is it | what is the volume at | à combien est le son
volume_tell: le volume est à combien ?
mute: Mute | Shut the sound off | Silence please | Coupe le son | Muet | Silence s'il te plaît | turn off the sound
mute: mute the computer | mute the sound | kill the sound | éteins le son | mets en sourdine | sound off
mute: enlève le son
unmute: Unmute | Put the sound back on | Remets le son | Réactive le son | turn the sound on | sound on
unmute: rallume le son
no_sound: I can't hear anything | There's no sound | Why is there no audio? | Je n'entends rien | Y a pas de son
no_sound: Pourquoi ça marche pas le son ? | the sound isn't working | j'ai plus de son | le son ne marche plus
volume_down =spotify: Turn down Spotify but not the call | Baisse Spotify mais pas l'appel | turn Spotify down
volume_down =game: Lower the game sound only
volume_down =jeu: Baisse juste le son du jeu
mute =chrome: mute Chrome | coupe le son de Chrome | turn off the sound in chrome
volume_set 40 =spotify: set Spotify to 40 percent volume | mets le son de Spotify à 40
sound_output: Play the sound through my headphones | Switch to the speakers | Passe le son sur mon casque
sound_output: Mets le son sur les enceintes | change the sound output | switch the audio to my headset
mic_off: Mute my microphone | Turn my mic off | Coupe mon micro | Désactive le micro | mute the mic | mic off
mic_on: unmute my mic | turn the microphone back on | réactive mon micro | rallume le micro
mic_tell: Is my microphone on? | Mon micro est activé ? | is my mic muted
pause: Pause the music | stop the video | Mets la musique en pause | arrête la vidéo | stop the music
pause: coupe la musique
pause: pause the song | pause that video | arrête la musique | turn off the music | hold on, stop the video
pause ?: Pause | en pause
play: Put the music back on | Remets la musique | resume the music | start the music again | reprends la musique
play: play the music | play the video | relance la vidéo | play music | lance la musique | mets de la musique
play ?: Play | Lecture | resume
next: Next song | Skip this one | I don't like this song | Chanson suivante | Passe celle-là
next: J'aime pas cette chanson
next: next track | skip this song | play the next song | morceau suivant | change the song | musique suivante
previous: Go back to the previous song | Remets la chanson d'avant | previous track | last song
previous: la chanson précédente
restart_track: Play that one again from the start | Remets-la depuis le début | start the song over
restart_track: restart the video
restart_track: replay this song | play this song from the beginning | recommence la chanson
what_plays: What's this song? | Who sings this? | C'est quoi cette chanson ? | Qui chante ça ? | what's playing
what_plays: what song is this | c'est qui qui chante | what am I listening to | quel est le titre de cette chanson
seek +30: Skip ahead 30 seconds | Avance de 30 secondes | skip forward thirty seconds | fast forward 30 seconds
seek -10: go back 10 seconds | rewind ten seconds | reviens 10 secondes en arrière | recule de 10 secondes
seek -15 ?: Go back a bit, I missed it | Reviens un peu en arrière, j'ai raté | rewind a bit
pause in1200: Stop the music in 20 minutes | Arrête la musique dans 20 minutes | turn off the music in twenty minutes
pause in1800: Turn off the music in half an hour | Coupe la musique dans une demi-heure
shuffle: Shuffle my music | Active le mode aléatoire | shuffle on | turn on shuffle | lecture aléatoire
shuffle off: turn off shuffle | désactive le mode aléatoire
repeat_track: Play this on repeat | Mets-la en boucle | repeat this song | loop this song | put this song on repeat
dimmer: The screen's too bright | Dim the screen | L'écran est trop lumineux | Baisse la luminosité | It's too bright
dimmer: turn the brightness down | make the screen darker | reduce brightness | the screen is hurting my eyes
dimmer bit: dim the screen a little | baisse un peu la luminosité
brighter: I can't see anything on this screen | Make it brighter | On voit rien sur cet écran | Augmente la luminosité
brighter: brightness up | the screen is too dark | l'écran est trop sombre | monte la luminosité | brighten the screen
brightness_set 50: Set the brightness to 50 percent | Mets la luminosité à 50 pour cent | brightness 50
brightness_set 50: screen at half brightness
brightness_set 100: Full brightness | Luminosité à fond | brightness to maximum | luminosité au max
brightness_tell: what's the brightness | how bright is my screen
night_light: Turn on night light | Make the screen warmer | Active l'éclairage nocturne | Mets l'écran en plus chaud
night_light: Enlève la lumière bleue | turn on the blue light filter
dark: Turn on dark mode | Make everything dark | Mets le mode sombre | Passe tout en noir | dark mode
dark: enable dark mode
light: Go back to light mode | Turn dark mode off | Remets le mode clair | Enlève le mode sombre | light mode please
text_size: Everything is too small | Make the text bigger everywhere | Tout est trop petit | Agrandis le texte partout
pointer: My mouse pointer is too small | I keep losing the cursor | Le curseur est trop petit
pointer: Je perds tout le temps la souris | make the cursor bigger
wallpaper: Change my wallpaper | Change mon fond d'écran | change the desktop background
screen_off: Turn the screen off | Just switch off the display | Éteins l'écran | Éteins juste l'écran, pas l'ordi
screen_off: turn off my monitor | switch the monitors off | turn off the screen but not the computer
lock: Lock my computer | I'm stepping away, lock it | Verrouille l'ordi | Je m'absente, verrouille | lock the screen
lock: lock | lock the pc | verrouille la session | bloque l'ordinateur
sleep: Go to sleep mode | Put the PC to sleep | Mets l'ordi en veille | Mets-le en veille | put the computer to sleep
restart: Restart the computer | Reboot please | Redémarre l'ordi | Relance le PC s'il te plaît | restart my laptop
shut_down: Shut down | Turn the computer off | I'm done for the day | Éteins l'ordinateur | Arrête le PC
shut_down: J'ai fini pour aujourd'hui, éteins tout | shut down the computer | power off | switch off the pc
shut_down in3600: Shut down in an hour | Éteins l'ordi dans une heure | turn off the computer in 1 hour
shut_down at23:00: Turn off at 11 tonight | Éteins le PC à 23 heures | shut down at 11 pm
shut_down at23:00: shut the computer down at 23:00
restart in600: restart the computer in ten minutes
cancel_shutdown: Cancel the shutdown | No wait, don't turn it off | Annule l'arrêt | Non attends, l'éteins pas
cancel_shutdown: abort the shutdown | annule l'extinction | cancel the restart
sign_out: Sign me out | Log off | Déconnecte-moi | Ferme ma session | log me out | sign out
stay_awake: Keep the screen on | Don't let it go to sleep, I'm presenting | Garde l'écran allumé
stay_awake: keep the computer awake
stay_awake: don't let the screen turn off | empêche la mise en veille | faut pas qu'il se mette en veille | stay awake
stay_awake for7200: keep the screen on for 2 hours | garde l'écran allumé pendant deux heures
may_sleep: you can sleep again | let the computer sleep again | allow the screen to turn off again
battery_saver: Turn on battery saver | Save my battery | Active l'économiseur de batterie | Économise la batterie
wifi_off: Turn the Wi-Fi off | Coupe le wifi | wifi off | disable wifi | désactive le wi-fi | switch off the wireless
wifi_on: Turn the Wi-Fi back on | Rallume le wifi | wifi on | enable wi-fi | active le wifi
wifi_list: What networks are there? | Il y a quels réseaux wifi ? | show me the available wifi networks
network_tell: Which Wi-Fi am I on? | Am I connected? | Je suis sur quel wifi ? | Je suis connecté là ?
network_tell: is the wifi on
network_tell: am I online | what network am I connected to | est-ce que j'ai internet
no_internet: The internet isn't working | Internet marche plus | the wifi is not working | I have no internet
no_internet: Why is my connection so slow? | Pourquoi ça rame la connexion ? | j'ai plus internet
no_internet: the internet is down
bluetooth_on: Turn on Bluetooth | Active le Bluetooth | bluetooth on | enable bluetooth | switch bluetooth on
bluetooth_off: Bluetooth off | Coupe le Bluetooth | turn off bluetooth | désactive le bluetooth
bluetooth_tell: is bluetooth on | le bluetooth est activé ?
bluetooth_add: Connect my headphones | Pair a new mouse | Add a Bluetooth device | Connecte mon casque
bluetooth_add: Associe une nouvelle souris | Ajoute un appareil Bluetooth | connect my earbuds
bluetooth_add: Mes écouteurs se connectent pas
airplane: Turn on airplane mode | Flight mode off | Active le mode avion | Enlève le mode avion
hotspot: Share my connection with my phone | Turn on the hotspot | Active le partage de connexion
hotspot: Partage ma connexion avec mon téléphone
screenshot: Take a screenshot | Capture my screen | Fais une capture d'écran | Prends l'écran en photo | screenshot
screenshot: take a screenshot of the screen | prends une capture | grab a screenshot | capture d'écran
screenshot: take a screen shot
screenshot_area: Let me capture just a part of the screen | Screenshot this area | Capture juste un bout de l'écran
screenshot_area: Je veux capturer une zone | take a screenshot of a region | capture an area of the screen
screenshot_window: Screenshot only this window | Capture seulement cette fenêtre | take a screenshot of this window
last_screenshot: Show me my last screenshot | Montre-moi ma dernière capture | open the last screenshot
screenshots_folder: Where do my screenshots go? | Elles sont où mes captures ? | open my screenshots folder
record_screen: Record my screen | Film what I'm doing | Enregistre mon écran | Filme ce que je fais
record_screen: start recording the screen
battery: How much battery do I have left? | Do I need to plug it in? | Il me reste combien de batterie ?
battery: battery level
battery: Faut que je le branche ? | what's my battery at | is my laptop charging | battery | combien de batterie
disk: How much space is left on my disk? | Is my drive full? | Il me reste combien de place sur le disque ?
disk: Mon disque est plein ? | how much free space do I have | disk space | how full is my hard drive
load: What's using all my memory? | Why is my computer so slow? | Qu'est-ce qui prend toute la mémoire ?
load: Pourquoi mon ordi rame ? | my computer is slow | what is slowing down my pc | l'ordinateur est lent
address: What's my IP address? | What's this computer's address on the network? | C'est quoi mon adresse IP ?
address: Quelle est l'adresse de ce PC sur le réseau ? | my ip
about: What are my computer's specs? | How much RAM do I have? | C'est quoi la configuration de mon PC ?
about: J'ai combien de RAM ?
version: Which version of Windows do I have? | J'ai quelle version de Windows ? | what windows version is this
updates: Am I up to date? | Je suis à jour ? | check for updates | update windows | are there any updates
uptime: How long has the PC been on? | When did I last restart? | Ça fait combien de temps que le PC est allumé ?
uptime: J'ai redémarré quand la dernière fois ? | uptime
camera_use: Is something using my camera? | Il y a un truc qui utilise ma caméra ? | is my webcam on
clipboard_tell: What's on my clipboard? | Read what I copied | J'ai quoi dans le presse-papiers ?
clipboard_tell: Lis ce que j'ai copié
clipboard_clear: Clear my clipboard | Wipe what I copied | Vide le presse-papiers | Efface ce que j'ai copié
clipboard_history: Show me what I copied earlier | Montre ce que j'ai copié tout à l'heure | show my clipboard history
bin_empty: Empty the recycle bin | Take out the trash | Vide la corbeille | Tu peux vider la poubelle ?
bin_empty: empty the trash
bin_tell: What's in the trash? | Il y a quoi dans la corbeille ? | how full is the recycle bin
bin_restore: Get back the file I deleted | I deleted something by accident | Récupère le fichier que j'ai supprimé
bin_restore: J'ai supprimé un truc sans faire exprès | restore the deleted file
free_space: Free up some space | Clean up my computer | Libère de la place | Fais le ménage sur mon ordi
quiet: Turn on do not disturb | I need to concentrate | Active ne pas déranger | Faut que je me concentre
quiet: Notifications back on | Turn off do not disturb | Remets les notifications | Enlève ne pas déranger
quiet: Stop all these notifications | Arrête toutes ces notifications | turn off notifications
show_desktop: show the desktop | minimize everything | affiche le bureau | réduis tout | minimize all windows
show_desktop: show me my desktop | clear the screen | réduis toutes les fenêtres | go to the desktop
windows_back: bring my windows back | restore all windows | remets les fenêtres | rouvre toutes les fenêtres
help: What can you do? | Help | What can I say? | Tu sais faire quoi ? | Aide-moi
help: Qu'est-ce que je peux te demander ?
did_what: What did you just do? | What have you changed? | Tu viens de faire quoi ? | T'as changé quoi ?
undo: Undo that | Put it back how it was | Annule ça | Remets comme avant | change it back
more bit: A bit more | Encore un peu | un peu plus
more: more | encore
less: No, less than that | Non, moins que ça
less bit: a bit less | un peu moins
volume_up lot: Even louder | Encore plus fort | much louder
there: Are you there? | Can you hear me? | Tu es là ? | Tu m'entends ?
joke: Tell me a joke | Make me laugh | Raconte-moi une blague | Fais-moi rire
coin: Flip a coin | Pile ou face ? | toss a coin | heads or tails
dice: roll a dice | roll the dice | lance un dé
number 1-100: Pick a number between 1 and 100 | Choisis un nombre entre 1 et 100
thanks: Thanks | Good job | Merci | C'est parfait, merci | thank you so much
hello: Good morning | Bonjour | hello | hi there | salut
how_are_you: How are you? | Ça va ? | how are you doing | comment vas-tu
"""

SEVERAL = """
mute + lock: Mute the sound and lock the PC | Coupe le son et verrouille l'ordi
wifi_off + bluetooth_off: turn off wifi and bluetooth | coupe le wifi et le bluetooth | turn wifi and bluetooth off
volume_down + brighter: turn the volume down and the brightness up
volume_set 20 + dark: set the volume to 20 percent and turn on dark mode
mute + screen_off + lock: mute the sound, turn off the screen and lock the computer
"""

# Requests about something else that share words with those above.
OTHERS = """
open the sound settings | turn the page | turn down the invitation from Paul | mute the conversation in Teams
play chess with me | play some jazz | next | skip | back | go back | stop | stop recording | continue
turn off the alarm | turn off the lights in the hall | cancel the meeting | cancel | restart the server
shut the door | close the window in the kitchen | lock the cells in this sheet | lock the file | sleep on it
take a picture of my passport | copy that to Paul | paste it here | copy this text | empty the cart | empty this folder
delete the last screenshot | send the screenshot to Paul | insert a screenshot into the document
what is the battery capacity of a Tesla | how do I turn off the wifi | don't mute the sound | do not lock the computer
write "turn the volume up" in the document | search for how to restart a computer | email Paul that the wifi is off
set the brightness of the picture to 50 | make the picture brighter | make the text bigger | make the title dark blue
what is the volume of a cube | the volume of sales is up | show me the sound of music | play the piano | full screen
turn it off | turn it on | make it dark blue | volume of the box | undo the sorting | undo the last change in Word
remind me to charge the battery | set a timer for 20 minutes | what time is it | open spotify | open the recycle bin
restart word | shut down Chrome | sign out of Gmail | log out of Netflix | pause the download | stop the server
is the store open | thanks for the report, now send it | hello world program | more information | less than ten
type hello | write thanks | lock and load | screen recording folder | open the clipboard app | record a macro
find the file about bluetooth | wifi password for the office | print the screenshot | mute everyone in the meeting
the desktop computer costs 500 euros | show the desktop folder of the server | clear the search field | clear all
how much memory does a cat have | who sings yellow submarine | what song won eurovision in 1974
"""


def brief(wish: Wish) -> str:
    """Write a wish as the tables above do."""
    parts = [wish.do]
    if wish.number is not None:
        parts.append(f"by{wish.number}" if wish.relative else str(wish.number))
    if wish.do == "seek":
        parts.append(f"{wish.seconds:+.0f}")
    elif wish.seconds is not None:
        parts.append(f"{'for' if wish.lasting else 'in'}{wish.seconds:.0f}")
    if wish.at is not None:
        parts.append(f"at{wish.at[0]:02d}:{wish.at[1]:02d}")
    if wish.size != "some":
        parts.append(wish.size)
    if wish.off:
        parts.append("off")
    if wish.name:
        parts.append(f"={wish.name}")
    if wish.span is not None:
        parts.append(f"{wish.span[0]}-{wish.span[1]}")
    if not wish.sure:
        parts.append("?")
    return " ".join(parts)


def _table(text: str) -> list[tuple[str, str]]:
    rows = []
    for line in text.strip().splitlines():
        meant, _, said = line.partition(": ")
        rows += [(phrase.strip(), meant) for phrase in said.split(" | ")]
    return rows


@pytest.mark.parametrize(("said", "meant"), _table(SAID) + _table(SEVERAL))
def test_what_is_meant(said: str, meant: str) -> None:
    found = wishes.understand(said)
    assert found is not None, "not understood"
    assert " + ".join(map(brief, found)) == meant


@pytest.mark.parametrize(
    "said", [phrase.strip() for line in OTHERS.strip().splitlines() for phrase in line.split(" | ") if phrase.strip()]
)
def test_other_requests_are_left_alone(said: str) -> None:
    found = wishes.understand(said)
    assert found is None or all(wish.name for wish in found), [brief(wish) for wish in found or ()]


@pytest.mark.parametrize(
    ("said", "french"),
    [
        ("Mute the sound", False),
        ("Coupe le son", True),
        ("volume 30", False),
        ("Volume à 30", True),
        ("bluetooth off", False),
    ],
)
def test_the_language_is_noticed(said: str, french: bool) -> None:
    found = wishes.understand(said)
    assert found is not None
    assert found[0].french is french


@pytest.mark.parametrize(
    "said",
    [
        "Um, could you, you know, turn the, uh, volume down",
        "I'd like you to maybe turn down the volume, if that's OK",
        "Euh, tu pourrais, genre, baisser le, euh, le volume",
        "J'aimerais bien que tu baisses le son si ça te dérange pas",
        "hey, would you mind turning the volume down for me please",
        "est-ce que tu pourrais baisser le son s'il te plaît",
    ],
)
def test_hesitation_and_politeness_do_not_matter(said: str) -> None:
    found = wishes.understand(said)
    assert found is not None
    assert [wish.do for wish in found] == ["volume_down"]


def test_a_very_long_text_is_not_a_wish() -> None:
    assert wishes.understand("turn the volume down " * 200) is None


# Asked by real people of a voice assistant. The rules took each of them for something it is not: a lamp for the dark
# mode, a question about notifications for do not disturb, a new album for the previous song.
MISTAKEN = """
turn off the light | switch the light off | turn the light on | éteins la lumière | it's awfully dark in here |
il fait sombre ici | i want the lights less brighter | turn the lights down | change the color of this light |
what are my notifications | do i have any notifications | how many notifications do i have on facebook |
notifications | j'ai des notifications | remove playlist | supprime la playlist | supprime cette chanson |
what happened with it | you would not believe what happened | couper le son quand je ne suis pas à la maison |
play the last album | play the last podcast | joue mon dernier podcast |
will i need to be warm today | is it warm | change the volume of the speakers
"""


@pytest.mark.parametrize("said", [one.strip() for one in MISTAKEN.replace("\n", " ").split("|")])
def test_a_request_that_only_shares_words_is_not_taken(said: str) -> None:
    found = wishes.meant(said)
    assert found is None, [brief(wish) for wish in found]


@pytest.mark.parametrize(
    ("said", "meant"),
    [
        ("please turn up the speaker volume", "volume_up"),
        ("baisse le volume des enceintes", "volume_down"),
        ("alexa turn the volume up", "volume_up"),
        ("monte le volume des hauts-parleurs", "volume_up"),
        ("pourriez-vous baisser le ton", "volume_down"),
        ("lower your voice", "volume_down"),
        ("speak louder please", "volume_up"),
        ("parle plus fort", "volume_up"),
        ("parle moins fort s'il te plaît", "volume_down"),
        ("activer répéter", "repeat_track"),
        ("move to the next episode", "next"),
        ("proceed to the next song", "next"),
        ("passe à l'épisode suivant", "next"),
        ("mets les haut-parleurs en silencieux", "mute"),
        ("répète la chanson en cours", "repeat_track"),
        ("who sung this", "what_plays"),
        ("who sang this song", "what_plays"),
        ("qui a chanté ça", "what_plays"),
        ("shuffle entire library", "shuffle"),
        ("shuffle all my songs", "shuffle"),
        ("hey siri, turn the volume up", "volume_up"),
        ("ok google mets le son à 30", "volume_set 30"),
        ("skip to the next episode", "next"),
        ("next episode please", "next"),
        ("épisode suivant", "next"),
        ("réactive le haut-parleur", "unmute"),
        ("turn off notifications", "quiet"),
        ("no more notifications please", "quiet"),
        ("play the last song", "previous"),
        ("i can't see anything, it's too dark", "brighter"),
        ("make the screen warmer", "night_light"),
        ("i want to hear a joke", "joke"),
        ("tell me a funny joke", "joke"),
        ("know any good jokes", "joke"),
        ("tell me another joke", "joke"),
        ("tu connais une bonne blague", "joke"),
        ("raconte-moi une autre blague", "joke"),
    ],
)
def test_the_same_words_where_they_are_meant(said: str, meant: str) -> None:
    found = wishes.meant(said)
    assert found is not None, "not understood"
    assert [brief(wish) for wish in found] == [meant]


# A question or a report must never change anything; at most it is answered.
QUESTIONS_AND_REPORTS = """
did I turn off the wifi | was the wifi turned off | is the wifi turned off | did I lock the computer |
did I mute my microphone | is the sound turned up | was the sound turned down | will the computer restart |
do I need to restart the computer | should I restart the computer | has the computer been locked |
faut-il redémarrer l'ordinateur | est-ce que j'ai coupé le wifi | est-ce que le son est baissé |
est-ce que j'ai verrouillé l'ordinateur | why did the volume go down | why did the brightness go down |
why was the sound turned down | pourquoi le volume a baissé | pourquoi la luminosité a baissé |
pourquoi le son est baissé | I turned off the wifi | I already muted the sound | I just locked the computer |
j'ai coupé le son | j'ai déjà éteint le wifi | on a baissé le volume | le volume a baissé | did the volume go down |
does the computer restart | is dark mode turned on | was the screen turned off | when did the computer restart |
dois-je redémarrer le PC | did you turn off the bluetooth | tu as coupé le son | was the music paused
"""


@pytest.mark.parametrize("said", [one.strip() for one in QUESTIONS_AND_REPORTS.replace("\n", " ").split("|")])
def test_a_question_or_a_report_changes_nothing(said: str) -> None:
    found = wishes.meant(said) or ()
    assert not [wish.do for wish in found if wishes.changes(wish.do)]


@pytest.mark.parametrize(
    ("said", "do"),
    [
        ("did I turn off the wifi", "network_tell"),
        ("was the wifi turned off", "network_tell"),
        ("did I mute my microphone", "mic_tell"),
        ("am I muted", "mic_tell"),
        ("is the sound turned up", "volume_tell"),
        ("est-ce que le son est baissé", "volume_tell"),
        ("did I turn off the bluetooth", "bluetooth_tell"),
        ("why is my screen so dim", "brighter"),
        ("why is the screen so dark", "brighter"),
        ("the screen is too dim", "brighter"),
        ("dim the screen", "dimmer"),
        ("why is it so loud", "volume_down"),
        ("why is the sound so quiet", "volume_up"),
        ("why is the screen so bright", "dimmer"),
        ("pourquoi c'est si fort", "volume_down"),
        ("will you turn off the wifi", "wifi_off"),
        ("do you mind turning the volume down", "volume_down"),
        ("est-ce que tu peux couper le son", "mute"),
        ("I want the volume turned down", "volume_down"),
        ("j'ai besoin que tu coupes le son", "mute"),
    ],
)
def test_a_question_is_answered_and_a_complaint_helped(said: str, do: str) -> None:
    found = wishes.meant(said)
    assert found is not None and [wish.do for wish in found] == [do]


@pytest.mark.parametrize(
    ("said", "do"),
    [
        ("mute me", "mic_off"), ("can you mute me", "mic_off"), ("mute myself", "mic_off"),
        ("mets-moi en muet", "mic_off"), ("coupe-moi le micro", "mic_off"), ("unmute me", "mic_on"),
        ("unmute myself please", "mic_on"), ("mute the computer for me", "mute"), ("mets-moi le son en muet", "mute"),
        ("stop my video", None), ("turn off my video", None), ("start my video", None), ("turn my video on", None),
        ("coupe ma vidéo", None), ("active ma vidéo", None), ("pause the video", "pause"), ("play my video", "play"),
    ],
)  # fmt: skip
def test_me_in_a_call_is_the_microphone_and_not_the_speakers(said: str, do: str | None) -> None:
    found = wishes.meant(said)
    assert (found[0].do if found else None) == do


@pytest.mark.parametrize(
    "said",
    [
        "I hate dark mode", "I don't use dark mode", "I can't stand dark mode", "I'm not using dark mode",
        "there is no dark mode", "this site has no dark mode", "this app doesn't support dark mode",
        "I don't use airplane mode", "I'm leaving in an hour, lock the computer then", "I love dark mode",
        "je déteste le mode sombre", "j'aime pas le mode sombre", "il n'y a pas de mode sombre",
        "je n'utilise pas le mode avion", "my phone supports dark mode", "I don't need dark mode",
        "I'm out at five, shut down the computer later",
    ],
)  # fmt: skip
def test_a_statement_about_a_mode_is_no_order(said: str) -> None:
    assert wishes.meant(said) is None


@pytest.mark.parametrize(
    ("said", "at", "days"),
    [
        ("shut down the computer at 9 pm tomorrow", (21, 0, True), 1),
        ("shut down the computer tomorrow at 9 pm", (21, 0, True), 1),
        ("éteins le pc à 9 h demain", (9, 0, True), 1),
        ("éteins le pc demain soir à 9 h", (21, 0, True), 1),
        ("shut down at 11 tomorrow", (11, 0, True), 1),
        ("restart the computer at 5 tomorrow", (17, 0, True), 1),
        ("shut down at 9 pm", (21, 0, True), 0),
        ("shut down at 11", (11, 0, False), 0),
    ],
)
def test_tomorrow_is_kept(said: str, at: tuple[int, int, bool], days: int) -> None:
    found = wishes.meant(said)
    assert found is not None and (found[0].at, found[0].days) == (at, days)


# --- found by the second review: reports, plans and later times that were carried out at once -------------------------


@pytest.mark.parametrize(
    "said",
    [
        "the wifi was turned off",
        "the wifi turned off",
        "the wifi just switched off",
        "my wifi got turned off",
        "the sound was muted",
        "the sound has been muted",
        "the screen turned off",
        "the computer restarted",
        "I'm going to mute the sound",
        "I will turn off the wifi",
        "I'll lock the computer",
        "we were going to turn off the wifi",
        "stop turning off the wifi",
        "quit muting the sound",
        "on a déjà coupé le wifi",
        "on va couper le son",
        "je vais couper le son",
        "je vais éteindre l'ordinateur",
        "on a déjà verrouillé l'ordinateur",
        "le wifi a été coupé",
        "le son vient d'être coupé",
        "le wifi s'est coupé",
        "arrête de couper le son",
        "arrête de couper le wifi",
        "arrêtez de baisser le son",
        "évite de couper le son",
    ],
)
def test_reports_plans_and_stop_doing_that_change_nothing(said: str) -> None:
    found = wishes.meant(said)
    assert found is None or not any(wishes.changes(wish.do) for wish in found)


@pytest.mark.parametrize(
    ("said", "do"),
    [
        ("I want the wifi turned off", "wifi_off"),
        ("turn the wifi off", "wifi_off"),
        ("can you turn off the wifi", "wifi_off"),
        ("wifi off", "wifi_off"),
        ("tu peux couper le son", "mute"),
        ("coupe le son", "mute"),
        ("arrête la musique", "pause"),
        ("stop the music", "pause"),
        ("the wifi keeps annoying me, turn it off", "wifi_off"),
    ],
)
def test_orders_that_look_like_reports_stay_orders(said: str, do: str) -> None:
    found = wishes.meant(said)
    assert found is not None and [wish.do for wish in found] == [do]


@pytest.mark.parametrize(
    ("said", "hour", "days"),
    [
        ("shut down the computer at midnight tonight", 0, 0),
        ("éteins l'ordinateur à minuit ce soir", 0, 0),
        ("stop the music at midnight tonight", 0, 0),
        ("shut down the computer at 1 am tonight", 1, 0),
        ("shut down at 1 tonight", 1, 0),
        ("shut down at 2 tonight", 2, 0),
        ("shut down at 11 tonight", 23, 0),
        ("shut down at 9 tonight", 21, 0),
        ("shut down at 6 this evening", 18, 0),
        ("éteins l'ordinateur à 10 h ce soir", 22, 0),
        ("éteins l'ordinateur à 22 h ce soir", 22, 0),
    ],
)
def test_tonight_is_the_coming_night(said: str, hour: int, days: int) -> None:
    found = wishes.meant(said)
    assert found is not None and found[0].at is not None
    assert (found[0].at[0], found[0].at[2], found[0].days) == (hour, True, days)


@pytest.mark.parametrize(
    "said",
    ["mets en pause pour dix minutes", "mets la musique en pause pour dix minutes", "coupe la musique pour une heure",
     "pause the music for ten minutes", "mets en pause pendant dix minutes"],
)  # fmt: skip
def test_for_a_time_means_now(said: str) -> None:
    found = wishes.meant(said)
    assert found is not None and (found[0].do, found[0].lasting) == ("pause", True)


@pytest.mark.parametrize(
    "said",
    [
        "lock the computer in a bit",
        "turn off the wifi in a bit",
        "mute the sound in a little bit",
        "pause the music in a bit",
        "pause the music in a little while",
        "turn the volume down at 5",
        "turn the brightness down at 9",
        "baisse le son quand je pars",
        "I want you to lock the computer in a bit",
        "coupe le son quand le film est fini",
        "lock the computer when I leave",
        "coupe le wifi d'ici peu",
        "baisse le son à 5 heures",
    ],
)
def test_what_is_for_later_is_not_done_now(said: str) -> None:
    found = wishes.meant(said)
    assert found is None or not any(wishes.changes(wish.do) for wish in found)


@pytest.mark.parametrize(
    ("said", "do"),
    [
        ("I'm leaving at 5, turn the volume down", "volume_down"),
        ("I'll be back in a bit, lock the computer", "lock"),
        ("lock the computer, I'll be back in a bit", "lock"),
        ("I've already muted the sound, turn off the wifi", "wifi_off"),
        ("turn the volume down a bit", "volume_down"),
    ],
)
def test_what_is_said_around_an_order_does_not_change_it(said: str, do: str) -> None:
    found = wishes.meant(said)
    assert found is not None and [(wish.do, wish.number) for wish in found] == [(do, None)]


@pytest.mark.parametrize(
    ("said", "number"),
    [("set the volume at 5", 5), ("volume at 30", 30), ("put the sound at 5", 5), ("brightness at 40", 40),
     ("turn the volume down to 5", 5), ("mets le son à 20", 20), ("baisse le son à 20", 20),
     ("turn the volume up to 60", 60)],
)  # fmt: skip
def test_a_level_is_still_a_level(said: str, number: int) -> None:
    found = wishes.meant(said)
    assert found is not None and found[0].number == number

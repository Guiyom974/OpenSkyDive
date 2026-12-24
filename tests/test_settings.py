"""Tests for CR19: settings writing with backup, voice settings (EN/FR), first-run setup, updates, and Settings UI."""

from __future__ import annotations

import socket
import ssl
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QSystemTrayIcon

from openskydive import config as cfg
from openskydive import doctor, language, theme
from openskydive.cli import main as cli_main
from openskydive.cli import parser
from openskydive.config import RESTART_REQUIRED_KEYS, Config, ConfigError
from openskydive.hud import Bar, Display


def _qt() -> QApplication:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    if app.platformName() == "offscreen":
        QFont.insertSubstitution(theme.TEXT_FONT, "Segoe UI Variable")
    return app


# --- 1. Config writing with validation, comments, backup, and reload -------------------------------------------------


def test_config_save_validates_creates_backup_preserves_comments_and_reloads(tmp_path: Path) -> None:
    toml_path = tmp_path / "config.toml"
    original = (
        "# Top comment stays\n"
        'talk_key = "right alt"  # inline comment\n'
        "speak = true\n"
        "speech_speed = 1.05\n"
        'theme = "system"\n'
        "\n"
        "[contacts]\n"
        "# keep contact comment\n"
        'marek = "marek@example.com"\n'
    )
    toml_path.write_text(original, encoding="utf-8")

    updated = cfg.save(
        {
            "speech_speed": 0.9,
            "theme": "dark",
            "bar_size": "large",
            "mcp_pictures": False,
            "contacts": {"marek": "marek@example.com", "claire": "claire@example.org"},
        },
        path=toml_path,
    )
    assert updated.speech_speed == pytest.approx(0.9)
    assert updated.theme == "dark"
    assert updated.bar_size == "large"
    assert updated.mcp_pictures is False
    assert updated.contacts == {"marek": "marek@example.com", "claire": "claire@example.org"}

    bak = tmp_path / "config.toml.bak"
    assert bak.exists()
    assert bak.read_text(encoding="utf-8") == original

    written = toml_path.read_text(encoding="utf-8")
    assert "# Top comment stays" in written
    assert "# inline comment" in written
    assert "# keep contact comment" in written
    assert cfg.load(toml_path) == updated


def test_config_save_refuses_invalid_values_without_touching_file_or_backup(tmp_path: Path) -> None:
    toml_path = tmp_path / "config.toml"
    original = 'talk_key = "right alt"\nspeech_speed = 1.05\n'
    toml_path.write_text(original, encoding="utf-8")

    for bad in (
        {"speech_speed": 5.0},
        {"talk_key": "f99"},
        {"theme": "neon"},
        {"bar_size": "huge"},
        {"unknown_key": 1},
        {"brain_url": "http://example.com:8080"},
        {"contacts": {"bob": "not-an-email"}},
        {"coder": "claude", "helpers": ()},
    ):
        with pytest.raises(ConfigError):
            cfg.save(bad, path=toml_path)
        assert toml_path.read_text(encoding="utf-8") == original
        assert not (tmp_path / "config.toml.bak").exists()


def test_config_defaults_keep_optional_and_safety_features_off() -> None:
    c = Config()
    assert c.bar_size == "normal"
    assert c.pause_minutes == 15
    assert c.mcp_pictures is False
    assert c.hands_free is False
    assert c.history_pictures is False
    assert c.helpers == ()


def test_config_save_handles_quoted_and_dotted_keys_in_contacts_and_tips_across_update_and_delete(
    tmp_path: Path,
) -> None:
    toml_path = tmp_path / "config.toml"
    toml_path.write_text(
        'theme = "light"\n\n[tips]\n# keep tip comment\n"excel.exe" = "Use F2."\n',
        encoding="utf-8",
    )

    first = cfg.save(
        {
            "contacts": {"Jean Paul": "jean@example.com", "john.doe": "john@example.com"},
            "tips": {"excel.exe": "Use F2.", "word.exe": "Use Ctrl+S."},
        },
        path=toml_path,
    )
    assert first.contacts == {"Jean Paul": "jean@example.com", "john.doe": "john@example.com"}
    assert first.tips == {"excel.exe": "Use F2.", "word.exe": "Use Ctrl+S."}

    # Second save updates one quoted key and deletes the others without triggering duplicate-key ConfigError.
    second = cfg.save(
        {
            "contacts": {"Jean Paul": "jp@example.org"},
            "tips": {"excel.exe": "Use Ctrl+Enter."},
        },
        path=toml_path,
    )
    assert second.contacts == {"Jean Paul": "jp@example.org"}
    assert second.tips == {"excel.exe": "Use Ctrl+Enter."}
    reloaded = cfg.load(toml_path)
    assert reloaded.contacts == {"Jean Paul": "jp@example.org"}
    assert reloaded.tips == {"excel.exe": "Use Ctrl+Enter."}
    assert "# keep tip comment" in toml_path.read_text(encoding="utf-8")

    # Deleting all quoted contacts must not let old lines silently survive.
    cleared = cfg.save({"contacts": {}}, path=toml_path)
    assert cleared.contacts == {}
    assert cfg.load(toml_path).contacts == {}


# --- 2. Voice settings (English & French) and safety-key refusal -----------------------------------------------------


def test_voice_settings_english_and_french_round_trip(tmp_path: Path) -> None:
    from openskydive.quick import understand_setting

    c = Config()
    slower = understand_setting("speak slower", c)
    assert slower is not None and slower.action == "save"
    assert slower.changes["speech_speed"] < c.speech_speed
    assert "0.9x" in slower.message

    quiet = understand_setting("stop talking out loud", c)
    assert quiet is not None and quiet.action == "save"
    assert quiet.changes == {"speak": False}

    dark = understand_setting("use the dark theme", c)
    assert dark is not None and dark.action == "save"
    assert dark.changes == {"theme": "dark"}

    # Guide question "Where do I turn on dark mode?" must NOT be hijacked by voice theme command.
    assert understand_setting("Where do I turn on dark mode?", c) is None

    bigger = understand_setting("make the bar bigger", c)
    assert bigger is not None and bigger.action == "save"
    assert bigger.changes == {"bar_size": "large"}

    talk = understand_setting("change the talk key to F9", c)
    assert talk is not None and talk.action == "save"
    assert talk.changes == {"talk_key": "f9"}
    assert "restart" in talk.message.casefold()

    open_cmd = understand_setting("open settings", c)
    assert open_cmd is not None and open_cmd.action == "open"

    # French twins via language.to_english
    for fr_text, expected_changes in (
        ("parle moins vite", {"speech_speed": 0.9}),
        ("arrête de parler à voix haute", {"speak": False}),
        ("utilise le thème sombre", {"theme": "dark"}),
        ("agrandis la barre", {"bar_size": "large"}),
        ("change la touche pour parler en f9", {"talk_key": "f9"}),
    ):
        translated = language.to_english(fr_text)
        assert translated is not None, f"missing FR rule for {fr_text!r}"
        cmd = understand_setting(translated.text, c)
        assert cmd is not None and cmd.action == "save"
        assert cmd.changes == expected_changes

    fr_open = language.to_english("ouvre les paramètres")
    assert fr_open is not None
    open_res = understand_setting(fr_open.text, c)
    assert open_res is not None and open_res.action == "open"


@pytest.mark.parametrize(
    ("phrase", "section"),
    [
        ("add Notepad to blocked windows", "safety"),
        ("remove bank from blocked windows", "safety"),
        ("turn on mcp pictures", "safety"),
        ("turn on mcp screenshots", "safety"),
        ("enable mcp screenshots", "safety"),
        ("change pause default to 60 minutes", "safety"),
        ("change default pause length to 30", "safety"),
        ("enable claude helper", "helpers"),
        ("add mimo helper", "helpers"),
        ("turn on history pictures", "privacy"),
        ("ajoute Notepad aux fenêtres bloquées", "safety"),
        ("active les images mcp", "safety"),
        ("active les captures d'écran mcp", "safety"),
        ("change la durée de pause par défaut à 30", "safety"),
        ("active l'assistant claude", "helpers"),
    ],
)
def test_safety_settings_are_refused_by_voice_and_open_settings_at_section(
    phrase: str, section: str, tmp_path: Path
) -> None:
    from openskydive.quick import understand_setting

    translated = language.to_english(phrase)
    english = translated.text if translated else phrase
    cmd = understand_setting(english, Config())
    assert cmd is not None
    assert cmd.action == "open"
    assert cmd.section == section
    assert cmd.changes == {}


def test_voice_invalid_talk_key_opens_voice_settings_without_saving_and_french_replies_translate() -> None:
    from openskydive.quick import understand_setting

    cmd = understand_setting("change the talk key to spacebar", Config())
    assert cmd is not None
    assert cmd.action == "open"
    assert cmd.section == "voice"
    assert cmd.changes == {}
    assert "Unknown talk key" in cmd.message

    assert "plus lentement (0.9x)" in language.reply("Speaking slower now (0.9x).", "fr")
    assert "plus vite (1.2x)" in language.reply("Speaking faster now (1.2x).", "fr")
    assert "vitesse normale" in language.reply("Speaking at normal speed (1.05x).", "fr")
    assert "F9" in language.reply("Talk key set to F9. Applies after a restart.", "fr")
    assert "redémarrage" in language.reply("Talk key set to F9. Applies after a restart.", "fr")
    assert "sécurité" in language.reply("Opening safety settings.", "fr")
    assert "inconnue" in language.reply("Unknown talk key; choose one of: f8, f9.", "fr")


def _fake_app_for_settings(tmp_path: Path) -> tuple[object, Path, list[Display]]:
    from openskydive.app import App

    _qt()
    toml_path = tmp_path / "config.toml"
    toml_path.write_text('theme = "light"\nspeech_speed = 1.05\n', encoding="utf-8")

    app = object.__new__(App)
    app.config = cfg.load(toml_path)
    app._config_path = toml_path
    app._setup_marker = tmp_path / "setup-done"
    app._palette = theme.DAY
    app._running = 0
    app._pending = None
    app._language = ""
    app._recording = False
    app._ready = True
    app._hands_free = False
    app._mouth = None
    app._mouth_loading = False
    app._pending_speech = None
    app._closing = False
    app._microphone = None
    app._hands_free_listener = None
    app._settings = None
    app._first_run = None
    app._chat = None
    app._history = None
    app.bar = Bar(theme.DAY)
    app.box = SimpleNamespace(isVisible=lambda: False, set_palette=lambda _p: None, set_bar_size=lambda _s: None)  # type: ignore[assignment]  # minimal test stub
    app.outline = SimpleNamespace(set_palette=lambda _p: None)  # type: ignore[assignment]  # minimal test stub
    app.pointer = SimpleNamespace(set_palette=lambda _p: None)  # type: ignore[assignment]  # minimal test stub
    app.border = SimpleNamespace(set_palette=lambda _p: None)  # type: ignore[assignment]  # minimal test stub
    app._overlays = {}
    app.tray = SimpleNamespace(setToolTip=lambda _t: None, showMessage=lambda *_a: None)  # type: ignore[assignment]  # minimal test stub
    app.guard = SimpleNamespace(talk_key=app.config.talk_key)  # type: ignore[assignment]  # minimal test stub
    app.session = SimpleNamespace(  # type: ignore[assignment]  # minimal test stub
        config=app.config,
        queue=None,
        macro_running=False,
        guiding=False,
        macros=None,
        is_mode_command=lambda _t: False,
        audit=SimpleNamespace(_save_pictures=False),
        clear_recent_requests=lambda: None,
        memory=SimpleNamespace(clear=lambda: 0),
        engine=SimpleNamespace(off=()),
        brain_name="",
        badge=lambda: "",
    )
    shown: list[Display] = []
    app._show = lambda d, hide_after=0: shown.append(d)  # type: ignore[method-assign]  # capture displayed status in test
    app._say = lambda _t: None  # type: ignore[method-assign]  # disable audio output in test
    app._update_audio_monitoring = lambda: None  # type: ignore[method-assign]  # disable audio loop in test
    return app, toml_path, shown


def test_app_request_saves_speak_slower_and_opens_safety_section_unchanged(tmp_path: Path) -> None:
    app, toml_path, shown = _fake_app_for_settings(tmp_path)

    app._request("speak slower")  # type: ignore[attr-defined]  # test helper returns object
    assert app.config.speech_speed == pytest.approx(0.9)  # type: ignore[attr-defined]  # test helper returns object
    assert cfg.load(toml_path).speech_speed == pytest.approx(0.9)
    assert "0.9x" in shown[-1].title

    before_text = toml_path.read_text(encoding="utf-8")
    app._request("add Notepad to blocked windows")  # type: ignore[attr-defined]  # test helper returns object
    assert toml_path.read_text(encoding="utf-8") == before_text
    assert app._settings is not None  # type: ignore[attr-defined]  # test helper returns object
    assert app._settings.current_section() == "safety"  # type: ignore[attr-defined]  # test helper returns object

    app._request("change the talk key to spacebar")  # type: ignore[attr-defined]  # test helper returns object
    assert toml_path.read_text(encoding="utf-8") == before_text
    assert app._settings.current_section() == "voice"  # type: ignore[attr-defined]  # test helper returns object
    assert "Unknown talk key" in shown[-1].title

    app._settings.close_for_good()  # type: ignore[attr-defined]  # test helper returns object
    app.bar.close()  # type: ignore[attr-defined]  # test helper returns object


# --- 3. Updates check (manual only, no telemetry, socket isolation) ---------------------------------------------------


def test_update_check_sends_only_user_agent_and_never_downloads(monkeypatch) -> None:
    from openskydive import __version__, updates

    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "tag_name": "v9.9.9",
                "html_url": "https://github.com/openskydive/openskydive/releases/tag/v9.9.9",
            },
        )

    info = updates.check_for_updates(transport=httpx.MockTransport(handler))
    assert len(captured) == 1
    req = captured[0]
    assert req.method == "GET"
    assert req.headers["user-agent"] == f"OpenSkyDive/{__version__}"
    # No authorization, cookies, or machine identifiers.
    assert "authorization" not in req.headers
    assert "cookie" not in req.headers
    assert info.newer is True
    assert info.latest == "9.9.9"
    assert info.notes_url == "https://github.com/openskydive/openskydive/releases/tag/v9.9.9"

    # Untrusted non-github notes URL is stripped.
    def untrusted(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"tag_name": "v0.1.0", "html_url": "javascript:alert(1)"})

    same = updates.check_for_updates(transport=httpx.MockTransport(untrusted))
    assert same.newer is False
    assert same.notes_url == ""


def test_update_check_asks_the_repository_of_this_project() -> None:
    """An address nobody owns could be registered by somebody else, whose releases would then be shown as ours."""
    from openskydive import updates

    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, json={"tag_name": "v0.1.0"})

    updates.check_for_updates(transport=httpx.MockTransport(handler))
    assert asked == ["https://api.github.com/repos/Guiyom974/OpenSkyDive/releases/latest"]


def test_update_check_verifies_certificates_with_the_store_of_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Antivirus programs that look into HTTPS put their certificate only there; checking is never switched off."""
    from openskydive import updates

    options: dict[str, object] = {}

    def client(**given: object) -> httpx.Client:
        options.update(given)
        raise httpx.ConnectError("no network in tests")

    monkeypatch.setattr(updates.httpx, "Client", client)
    with pytest.raises(updates.UpdateError, match="could not reach"):
        updates.check_for_updates()
    context = options.get("verify")
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.check_hostname


def test_update_check_rejects_oversized_streams_errors_redirects_bad_json_and_invalid_tags() -> None:
    from openskydive import updates

    with pytest.raises(updates.UpdateError, match="HTTPS"):
        updates.check_for_updates(url="http://api.github.com/repos/openskydive/openskydive/releases/latest")

    for status in (302, 404, 500):
        transport = httpx.MockTransport(lambda _req, code=status: httpx.Response(code, json={"tag_name": "v1.0.0"}))
        with pytest.raises(updates.UpdateError, match=f"HTTP {status}"):
            updates.check_for_updates(transport=transport)

    bad_json = httpx.MockTransport(lambda _req: httpx.Response(200, content=b"{not json"))
    with pytest.raises(updates.UpdateError, match="valid JSON"):
        updates.check_for_updates(transport=bad_json)

    for payload in ({"html_url": "https://github.com/x"}, {"tag_name": "not-a-version"}, {"tag_name": ""}):
        bad_tag = httpx.MockTransport(lambda _req, data=payload: httpx.Response(200, json=data))
        with pytest.raises(updates.UpdateError):
            updates.check_for_updates(transport=bad_tag)

    # Streaming cap must stop iterating before reading a huge body into memory.
    chunks_read = 0

    class _HugeStream(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal chunks_read
            for _ in range(20):
                chunks_read += 1
                yield b"x" * (64 * 1024)

    huge = httpx.MockTransport(lambda _req: httpx.Response(200, stream=_HugeStream()))
    with pytest.raises(updates.UpdateError, match="unexpectedly large"):
        updates.check_for_updates(transport=huge)
    assert chunks_read < 10


def test_no_non_loopback_connection_is_opened_when_update_not_asked(monkeypatch, tmp_path: Path) -> None:
    from openskydive.settings_panel import FirstRunWindow, SettingsWindow

    _qt()
    called: list[tuple[object, ...]] = []
    real_connect = socket.socket.connect

    def guard_connect(self: socket.socket, address: object) -> None:
        host = address[0] if isinstance(address, tuple) and address else ""
        if str(host) not in {"127.0.0.1", "::1"}:
            called.append((host, address))
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guard_connect)

    toml_path = tmp_path / "config.toml"
    win = SettingsWindow(theme.DAY, Config(), config_path=toml_path)
    win.show()
    win.save_button.click()
    win.close_for_good()

    wizard = FirstRunWindow(theme.DAY, Config(), config_path=toml_path, marker_path=tmp_path / "setup-done")
    wizard.show()
    wizard.finish_button.click()
    wizard.close_for_good()

    assert called == []


def test_cli_update_check_subcommand(monkeypatch, capsys) -> None:
    from openskydive import updates

    args = parser().parse_args(["update", "--check"])
    assert args.command == "update" and args.check is True

    monkeypatch.setattr(
        updates,
        "check_for_updates",
        lambda: updates.UpdateInfo(
            "0.1.0",
            "0.2.0",
            True,
            "https://github.com/openskydive/openskydive/releases/tag/v0.2.0",
            "Newer version 0.2.0 is available.",
        ),
    )
    assert cli_main(["update", "--check"]) == 0
    out = capsys.readouterr().out
    assert "0.2.0" in out
    assert "https://github.com/openskydive/openskydive/releases/tag/v0.2.0" in out

    # Without --check, `update` must not make any network call.
    called = False

    def fail_if_called() -> updates.UpdateInfo:
        nonlocal called
        called = True
        raise AssertionError("must not check updates without --check")

    monkeypatch.setattr(updates, "check_for_updates", fail_if_called)
    assert cli_main(["update"]) == 2
    assert called is False


def test_settings_window_rejects_invalid_contacts_and_first_run_can_skip(tmp_path: Path) -> None:
    from openskydive.settings_panel import FirstRunWindow, SettingsWindow, needs_setup

    _qt()
    toml_path = tmp_path / "config.toml"
    toml_path.write_text('your_name = "Alice"\n', encoding="utf-8")

    win = SettingsWindow(theme.DAY, cfg.load(toml_path), config_path=toml_path)
    win.select_section("people")
    win.contacts_edit.setPlainText("bob = not-an-email")
    win.save_button.click()
    assert "not valid" in win.status_label.text().casefold()
    assert cfg.load(toml_path).contacts == {}
    win.close_for_good()

    marker = tmp_path / "setup-done"
    wizard = FirstRunWindow(theme.NIGHT, Config(), config_path=toml_path, marker_path=marker, run_doctor=lambda _c: [])
    wizard.skip_button.click()
    assert needs_setup(marker) is False
    wizard.close_for_good()


def test_app_menus_include_settings_and_check_for_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6.QtWidgets import QMenu

    from openskydive.app import App

    qt = _qt()
    app = object.__new__(App)
    app.config = Config()
    app._qt = qt
    app._hands_free = False
    app.guard = SimpleNamespace(request_stop=lambda: None, talk_key="right alt")  # type: ignore[assignment]  # minimal test stub
    app.session = SimpleNamespace(mode="act", scope=None, waiver=SimpleNamespace(until=lambda: ""))  # type: ignore[assignment]  # minimal test stub
    menu = QMenu()
    app._add_menu_entries(menu)
    assert any(a.objectName() == "settings" and "Settings" in a.text() for a in menu.actions())

    monkeypatch.setattr(QSystemTrayIcon, "show", lambda _self: None)
    tray = app._make_tray(theme.DAY)
    tray_texts = [a.text() for a in app._menu.actions()]
    assert any("Settings" in t for t in tray_texts)
    assert any("Check for updates" in t for t in tray_texts)
    assert tray is not None


# --- 4. Settings UI, First-Run UI, bar sizes, keyboard navigation, and scaling ---------------------------------------


def test_settings_window_sections_targets_and_keyboard_walkthrough(tmp_path: Path) -> None:
    from openskydive.settings_panel import SECTIONS, FirstRunWindow, SettingsWindow

    _qt()
    toml_path = tmp_path / "config.toml"
    saved_configs: list[Config] = []

    for palette in (theme.DAY, theme.NIGHT):
        win = SettingsWindow(
            palette,
            Config(),
            config_path=toml_path,
            on_saved=saved_configs.append,
        )
        win.show()
        QApplication.processEvents()
        assert win.section_list.count() == len(SECTIONS)
        # Walk every section by selecting rows (keyboard-accessible list) and check target sizes >= 24 px.
        for idx, (key, _label) in enumerate(SECTIONS):
            win.section_list.setCurrentRow(idx)
            QApplication.processEvents()
            assert win.current_section() == key
        for btn in win.findChildren(QPushButton):
            assert btn.minimumHeight() >= 24

        # Tab key in QPlainTextEdit widgets must advance focus rather than inserting a tab character.
        for section, editor in (
            ("safety", win.blocked_windows_edit),
            ("safety", win.macro_folders_edit),
            ("people", win.contacts_edit),
            ("helpers", win.skills_edit),
        ):
            win.select_section(section)
            before = editor.toPlainText()
            editor.setPlainText("marek = marek@example.com" if editor is win.contacts_edit else "item")
            editor.setFocus()
            QApplication.processEvents()
            QTest.keyClick(editor, Qt.Key.Key_Tab)
            QApplication.processEvents()
            assert "\t" not in editor.toPlainText()
            editor.setPlainText(before)

        # Live theme switching must keep every label readable (>= 4.5:1 contrast).
        other_palette = theme.NIGHT if palette is theme.DAY else theme.DAY
        win.set_palette(other_palette)
        QApplication.processEvents()
        for lbl in win.findChildren(QLabel):
            if lbl in (win.status_label, win.privacy_status_label) and not lbl.text():
                continue
            fg = lbl.palette().color(QPalette.ColorRole.WindowText).name()
            assert theme.contrast(fg, other_palette.strap) >= 4.5
        win.set_palette(palette)
        QApplication.processEvents()

        # Change theme and bar size and save.
        win.select_section("look")
        win.theme_combo.setCurrentText("dark")
        win.bar_size_combo.setCurrentText("large")
        win.save_button.click()
        QApplication.processEvents()
        assert cfg.load(toml_path).theme == "dark"
        assert cfg.load(toml_path).bar_size == "large"
        # Change a restart-only key -> banner mentions restart.
        win.select_section("voice")
        win.talk_key_combo.setCurrentText("f9")
        win.save_button.click()
        QApplication.processEvents()
        assert "restart" in win.status_label.text().casefold()
        win.close_for_good()

    # FirstRunWindow also updates all label colours on live theme switch.
    wizard = FirstRunWindow(theme.DAY, Config(), config_path=toml_path, run_doctor=lambda _c: [])
    wizard.show()
    wizard.set_palette(theme.NIGHT)
    QApplication.processEvents()
    for lbl in wizard.findChildren(QLabel):
        if lbl is wizard.status_label and not lbl.text():
            continue
        fg = lbl.palette().color(QPalette.ColorRole.WindowText).name()
        assert theme.contrast(fg, theme.NIGHT.strap) >= 4.5
    wizard.close_for_good()


def test_settings_update_check_runs_off_gui_thread(tmp_path: Path) -> None:
    from openskydive import updates
    from openskydive.settings_panel import SettingsWindow

    _qt()
    gate = threading.Event()
    worker_threads: list[int] = []

    def slow_check() -> updates.UpdateInfo:
        worker_threads.append(threading.get_ident())
        gate.wait(2.0)
        return updates.UpdateInfo("0.1.0", "0.2.0", True, "https://github.com/x", "Newer version 0.2.0 is available.")

    win = SettingsWindow(theme.DAY, Config(), config_path=tmp_path / "config.toml", on_check_updates=slow_check)
    win.select_section("privacy")
    win.show()
    QApplication.processEvents()
    gui_tid = threading.get_ident()

    win.check_updates_button.click()
    assert not win.check_updates_button.isEnabled()
    assert "Checking" in win.privacy_status_label.text()
    gate.set()

    deadline = time.monotonic() + 2.0
    while not win.check_updates_button.isEnabled() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)

    assert win.check_updates_button.isEnabled()
    assert worker_threads and worker_threads[0] != gui_tid
    assert "0.2.0" in win.privacy_status_label.text()
    win.close_for_good()


def test_app_first_run_rerun_keeps_updated_settings_and_catches_config_error(tmp_path: Path) -> None:
    from openskydive.settings_panel import FirstRunWindow

    app, toml_path, _shown = _fake_app_for_settings(tmp_path)
    app._open_first_run()  # type: ignore[attr-defined]  # test helper returns object
    wizard = app._first_run  # type: ignore[attr-defined]  # test helper returns object
    assert wizard is not None
    wizard.close_for_good()

    # Change theme and speech_speed in config and apply live.
    updated = cfg.save({"theme": "dark", "speech_speed": 0.75}, path=toml_path)
    app._apply_config(updated)  # type: ignore[attr-defined]  # test helper returns object

    # Reopening FirstRunWindow and clicking Finish without changing mic/talk_key must not revert live settings.
    app._open_first_run()  # type: ignore[attr-defined]  # test helper returns object
    wizard.finish_button.click()
    QApplication.processEvents()
    assert app.config.theme == "dark"  # type: ignore[attr-defined]  # test helper returns object
    assert app.config.speech_speed == pytest.approx(0.75)  # type: ignore[attr-defined]  # test helper returns object

    # ConfigError during FirstRunWindow._finish is caught and shown without closing.
    broken = tmp_path / "broken.toml"
    broken.write_text("not = [valid\n", encoding="utf-8")
    bad_wizard = FirstRunWindow(
        theme.DAY, Config(), config_path=broken, marker_path=tmp_path / "m", run_doctor=lambda _c: []
    )
    bad_wizard.talk_key_combo.setCurrentText("f9")
    bad_wizard.show()
    bad_wizard.finish_button.click()
    QApplication.processEvents()
    assert bad_wizard.isVisible()
    assert bad_wizard.status_label.text()
    assert not (tmp_path / "m").exists()
    bad_wizard.close_for_good()
    app.bar.close()  # type: ignore[attr-defined]  # test helper returns object


def test_app_apply_config_live_mouth_session_history_restart_keys_and_talk_key_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openskydive import app as app_mod
    from openskydive.history import HistoryStore
    from openskydive.panels import HistoryWindow

    app, toml_path, _shown = _fake_app_for_settings(tmp_path)
    app._say = app_mod.App._say.__get__(app, app_mod.App)  # type: ignore[method-assign]  # exercise real _say

    spoken: list[str] = []
    hushed = 0

    class FakeMouth:
        speaking = False

        def __init__(self, voice: str = "af_heart", speed: float = 1.05) -> None:
            self.voice = voice
            self.speed = speed
            self.on_speaking = None

        def set_voice(self, voice: str, speed: float) -> None:
            self.voice = voice
            self.speed = speed

        def say(self, text: str) -> None:
            spoken.append(text)

        def hush(self) -> None:
            nonlocal hushed
            hushed += 1

        def close(self) -> None:
            pass

    fake_mouth = FakeMouth()
    app._mouth = fake_mouth  # type: ignore[attr-defined]  # test helper returns object
    app._apply_config(cfg.save({"speak": False}, path=toml_path))  # type: ignore[attr-defined]  # test helper returns object
    assert hushed == 1
    assert app._mouth is fake_mouth  # type: ignore[attr-defined]  # test helper returns object
    app._say("should not speak")  # type: ignore[attr-defined]  # test helper returns object
    assert spoken == []

    app._apply_config(cfg.save({"speak": True, "speech_speed": 0.9}, path=toml_path))  # type: ignore[attr-defined]  # test helper returns object
    assert fake_mouth.speed == pytest.approx(0.9)
    app._say("hello again")  # type: ignore[attr-defined]  # test helper returns object
    assert spoken == ["hello again"]

    # Starting with speak=False (_mouth=None) and turning speak=True loads Mouth in background.
    app._mouth = None  # type: ignore[attr-defined]  # test helper returns object
    app._relay = app_mod._Relay()  # type: ignore[attr-defined]  # test helper returns object
    monkeypatch.setattr(app_mod, "Mouth", FakeMouth)
    app._apply_config(cfg.save({"speak": False}, path=toml_path))  # type: ignore[attr-defined]  # test helper returns object
    app._apply_config(cfg.save({"speak": True}, path=toml_path))  # type: ignore[attr-defined]  # test helper returns object
    app._say("spoken after async load")  # type: ignore[attr-defined]  # test helper returns object
    deadline = time.monotonic() + 2.0
    while app._mouth is None and time.monotonic() < deadline:  # type: ignore[attr-defined]  # test helper returns object
        QApplication.processEvents()
        time.sleep(0.01)
    assert app._mouth is not None  # type: ignore[attr-defined]  # test helper returns object
    assert "spoken after async load" in spoken

    # Writer._name, Workflow._contacts, and HistoryWindow update live; restart-only keys are flagged.
    writer = SimpleNamespace(_name="Old")
    contacts_updates: list[dict[str, str]] = []
    workflow = SimpleNamespace(update_contacts=contacts_updates.append)
    app.session._writer = writer  # type: ignore[attr-defined]  # test helper returns object
    app.session._workflow = workflow  # type: ignore[attr-defined]  # test helper returns object
    app.session.update_config = lambda c: (  # type: ignore[attr-defined]  # test helper returns object
        setattr(app.session, "config", c),
        setattr(writer, "_name", c.your_name),
        workflow.update_contacts(c.contacts),
    )
    history = HistoryWindow(theme.DAY, HistoryStore(tmp_path / "logs", tmp_path / "pics"))
    app._history = history  # type: ignore[attr-defined]  # test helper returns object

    tips: list[str] = []
    app.tray = SimpleNamespace(setToolTip=tips.append, showMessage=lambda *_a: None)  # type: ignore[assignment,attr-defined]  # test helper stub
    app._apply_config(  # type: ignore[attr-defined]  # test helper returns object
        cfg.save(
            {
                "your_name": "Alice",
                "contacts": {"Marek": "marek@example.com"},
                "theme": "dark",
                "history_pictures": True,
                "talk_key": "f9",
            },
            path=toml_path,
        )
    )
    assert writer._name == "Alice"
    assert contacts_updates[-1] == {"Marek": "marek@example.com"}
    assert history._palette is theme.NIGHT
    assert "pictures on" in history.retention_label.text()
    # Tray tooltip keeps the active guard talk key ("Right Alt") until restart.
    assert "Right Alt" in tips[-1]
    for key in ("poe_points", "hands_free", "history_days", "history_picture_days"):
        assert key in RESTART_REQUIRED_KEYS
    history.close_for_good()
    app.bar.close()  # type: ignore[attr-defined]  # test helper returns object


def test_first_run_setup_three_steps_skip_and_marker(tmp_path: Path) -> None:
    from openskydive.settings_panel import FirstRunWindow, needs_setup

    _qt()
    marker = tmp_path / "setup-done"
    toml_path = tmp_path / "config.toml"
    assert needs_setup(marker) is True

    fake_findings = [
        doctor.Finding("ok", "Models", "14 files, 5.2 GB"),
        doctor.Finding("ok", "GPU", "12000 MiB free, 8000 needed"),
    ]
    wizard = FirstRunWindow(
        theme.DAY,
        Config(),
        config_path=toml_path,
        marker_path=marker,
        run_doctor=lambda _c: fake_findings,
    )
    wizard.show()
    QApplication.processEvents()
    assert wizard.stack.currentIndex() == 0
    wizard.next_button.click()
    assert wizard.stack.currentIndex() == 1
    wizard.talk_key_combo.setCurrentText("f9")
    wizard.next_button.click()
    assert wizard.stack.currentIndex() == 2
    assert "Models" in wizard.doctor_output.toPlainText()
    assert (
        "stays on this computer" in wizard.privacy_summary.text().casefold()
        or "local" in wizard.privacy_summary.text().casefold()
    )
    wizard.finish_button.click()
    assert needs_setup(marker) is False
    assert cfg.load(toml_path).talk_key == "f9"
    wizard.close_for_good()


def test_bar_applies_size_and_palette_live() -> None:
    _qt()
    bar = Bar(theme.DAY, bar_size="normal")
    bar.show_display(Display("ready", "Ready", "Hold Right Alt and speak."))
    normal_w = bar.width()
    normal_dial = bar.dial.height()
    normal_yes = bar.yes.height()
    bar.set_bar_size("large")
    bar.show_display(Display("ready", "Ready", "Hold Right Alt and speak."))
    assert bar.width() > normal_w
    assert bar.dial.height() > normal_dial
    assert bar.yes.height() > normal_yes
    assert bar.yes.minimumHeight() >= 24
    bar.set_palette(theme.NIGHT)
    assert bar.palette_ is theme.NIGHT
    bar.hide()
    assert not bar.isVisible()
    bar.set_bar_size("small")
    assert not bar.isVisible()
    bar.close()


def test_doctor_includes_settings_check() -> None:
    findings = list(doctor.check_settings(Config()))
    assert findings
    assert findings[0].level in {"ok", "note"}
    assert "theme" in findings[0].text.casefold()

"""Unit tests for the TUI runner's terminal isolation and service wiring."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from mailflow.config import MailFlowConfig
from mailflow_tui import runner as runner_module
from mailflow_tui.runner import tui_logging_config


def test_tui_logging_disables_console_without_changing_other_settings() -> None:
    config = MailFlowConfig.model_validate(
        {
            "general": {"timezone": "Asia/Shanghai"},
            "logging": {"level": "DEBUG", "console": True, "file": True, "jsonl": True},
        }
    )
    before = config.model_dump()
    adjusted = tui_logging_config(config)
    expected = config.model_dump()
    expected["logging"]["console"] = False
    assert adjusted.model_dump() == expected
    assert config.model_dump() == before


class TestRunTuiWiring:
    """The TUI must be able to persist config changes: it needs config_path."""

    def test_config_path_forwarded_to_start_service(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_file = tmp_path / "c.toml"
        config_file.write_text("[general]\ntimezone = 'UTC'\n", encoding="utf-8")
        captured: dict[str, Any] = {}

        class StubApp:
            return_code = 0

            def __init__(self, *_args: Any, **_kwargs: Any) -> None: ...

            async def run_async(self) -> None:
                return None

        class StubService:
            config_path: Path | None = None

            async def stop(self) -> None:
                return None

        async def fake_start_service(config: Any, **kwargs: Any) -> StubService:
            captured.update(kwargs)
            return StubService()

        monkeypatch.setattr(runner_module, "start_service", fake_start_service)

        def stub_router(service: Any) -> None:
            return None

        monkeypatch.setattr(runner_module, "CommandRouter", stub_router)
        monkeypatch.setitem(
            __import__("sys").modules,
            "mailflow_tui.app",
            type("_M", (), {"MailFlowApp": StubApp}),
        )

        asyncio.run(runner_module.run_local_host(str(config_file), with_server=False))
        assert captured["config_path"] == str(config_file)


class TestEnsureDefaultConfig:
    def test_missing_file_is_bootstrapped_from_example(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from mailflow_tui.runner import ensure_default_config

        monkeypatch.chdir(tmp_path)
        (tmp_path / "configs").mkdir()
        (tmp_path / "configs" / "example.toml").write_text("[general]\n", encoding="utf-8")

        target = str(tmp_path / "configs" / "development.toml")
        monkeypatch.setenv("TZ", "Asia/Shanghai")
        monkeypatch.setattr("locale.getlocale", lambda: ("Chinese (Simplified)_China", "936"))
        result = ensure_default_config(target)

        from mailflow.config import load_config

        config = load_config(target)
        assert config.general.language == "zh-CN"
        assert config.general.timezone == "Asia/Shanghai"
        assert result == target
        assert Path(target).is_file()

    def test_existing_file_is_left_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from mailflow_tui.runner import ensure_default_config

        monkeypatch.chdir(tmp_path)
        (tmp_path / "configs").mkdir()
        (tmp_path / "configs" / "development.toml").write_text(
            '[general]\ntimezone = "Asia/Shanghai"\n', encoding="utf-8"
        )
        (tmp_path / "configs" / "example.toml").write_text("[general]\n", encoding="utf-8")

        target = str(tmp_path / "configs" / "development.toml")
        assert ensure_default_config(target) == target
        assert 'timezone = "Asia/Shanghai"' in Path(target).read_text(encoding="utf-8")

    def test_no_example_means_no_bootstrap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from mailflow_tui.runner import ensure_default_config

        monkeypatch.chdir(tmp_path)
        target = str(tmp_path / "configs" / "development.toml")
        assert ensure_default_config(target) == target
        assert not Path(target).exists()

        from mailflow.i18n import I18n
        from mailflow_tui.cli import app
        from typer.testing import CliRunner

        cli = CliRunner()
        cli_target = "configs/development.toml"
        missing = cli.invoke(app, ["--config", cli_target, "--background"])
        assert missing.exit_code == 1
        assert I18n().t("sessions.config_missing", path=cli_target) in " ".join(
            missing.output.split()
        )
        assert not Path(target).exists()
        # Instance management remains available when the old configuration
        # has been removed; it never creates a service or a replacement config.
        monkeypatch.setenv("MAILFLOW_SESSION_DIR", str(tmp_path / "sessions"))
        assert cli.invoke(app, ["--config", cli_target, "list", "--json"]).exit_code == 0
        assert not Path(target).exists()

        Path(target).parent.mkdir(parents=True)
        Path(target).write_text('[general]\nworkers = "private-config-value"\n', encoding="utf-8")
        invalid = cli.invoke(app, ["--config", cli_target, "--background"])
        assert invalid.exit_code == 1
        assert "private-config-value" not in invalid.output and "Traceback" not in invalid.output
        assert I18n().t("sessions.config_invalid", path=cli_target) in " ".join(
            invalid.output.split()
        )


def test_instance_metadata_retains_start_version_and_reads_old_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from dataclasses import asdict
    from threading import Timer

    from mailflow import __version__
    from mailflow_tui.sessions import SessionInfo, outdated_instance

    info = SessionInfo(
        id="test",
        name="test",
        config=None,
        cwd=str(tmp_path),
        token="private",
        created_at="2026-12-02T00:00:00+00:00",
        version=__version__,
        revision="old",
    )
    assert outdated_instance(info, "new")
    assert not outdated_instance(info, "old")
    old = asdict(info)
    old.pop("version")
    old.pop("revision")
    assert SessionInfo(**old).version == ""
    monkeypatch.setenv("MAILFLOW_SESSION_DIR", str(tmp_path))
    info.save()
    stored = json.loads(info.path.read_text(encoding="utf-8"))
    assert stored["revision"] == "old" and stored["created_at"] == info.created_at

    # A frontend reading the old state must not crash the host publishing its port.
    with info.path.open(encoding="utf-8") as reader:
        release_reader = Timer(0.1, reader.close)
        release_reader.start()
        try:
            info.port = 12345
            info.save()
        finally:
            release_reader.join()
    stored = json.loads(info.path.read_text(encoding="utf-8"))
    assert stored["port"] == 12345 and stored["revision"] == "old"


@pytest.mark.parametrize("startup_delay", [0, 3.2])
async def test_attachment_connects_before_slow_theme_rendering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, startup_delay: float
) -> None:
    import threading
    from types import SimpleNamespace
    from typing import cast

    from mailflow_tui.sessions import SessionHost, SessionInfo, connect

    monkeypatch.setenv("MAILFLOW_SESSION_DIR", str(tmp_path))
    info = SessionInfo(
        id="attach",
        name="development",
        config=None,
        cwd=str(tmp_path),
        token="private",
        created_at="2026-12-03T00:00:00+00:00",
    )
    received = threading.Event()
    applied: list[str] = []

    def render_theme(mode: str) -> None:
        # The client must connect even if rendering occupies the host's loop.
        assert received.wait(5), "terminal connection waited for theme rendering"
        applied.append(mode)

    def ignore_refresh(**kwargs: Any) -> None:
        pass

    def ignore_callback(callback: Any) -> None:
        pass

    host = SessionHost(info)
    host.app = cast(
        Any,
        SimpleNamespace(
            set_terminal_background=render_theme,
            screen=SimpleNamespace(refresh=ignore_refresh),
            call_after_refresh=ignore_callback,
            show_startup_splash=lambda: None,
        ),
    )
    host.ready = True
    accept = host._connect  # pyright: ignore[reportPrivateUsage]

    async def cold_start(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(startup_delay)
        await accept(reader, writer)

    monkeypatch.setattr(host, "_connect", cold_start)
    await host.start()

    async def frontend() -> None:
        try:
            _reader, writer, response = await connect(info, "attach", terminal_background="light")
            assert response["state"] == "attached"
            writer.close()
            await writer.wait_closed()
        finally:
            received.set()

    try:
        await asyncio.to_thread(lambda: asyncio.run(frontend()))
        assert applied == ["light"]
    finally:
        received.set()
        await host.close()

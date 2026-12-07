"""NapCat deployment, existing installation compatibility and owned resources."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import shlex
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import Any, cast

import httpx
import mailflow_notify_onebot.gateway as gw_mod
import mailflow_notify_onebot.napcat_archive as archive_mod
import pytest
from mailflow_notify_onebot.gateway import (
    NapCatProvisioner,
    _instance_dir,  # pyright: ignore[reportPrivateUsage]
)

# the autouse _linux_env fixture stubs the runtime-lib preflight to []
# for install tests; keep the real implementation for the preflight test
_REAL_MISSING_LIBS = gw_mod._missing_qq_runtime_libs  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(autouse=True)
def _linux_env(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    # simulate the Linux host path (AppImage flow) regardless of the OS
    monkeypatch.setattr(gw_mod, "_IS_WINDOWS", False)

    # the CI/test host is not a QQ desktop image: pretend the runtime
    # libraries exist so the tests exercise the install/launch logic
    def _no_missing_libs() -> list[str]:
        return []

    monkeypatch.setattr(gw_mod, "_missing_qq_runtime_libs", _no_missing_libs)


@pytest.mark.asyncio
async def test_linux_start_launches_appimage_with_absolute_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    instance = _instance_dir("A-Bot-NapCat-5baf4a")
    monkeypatch.setenv("NAPCAT_WEBUI_PREFERRED_PORT", "65000")
    instance.mkdir(parents=True, exist_ok=True)
    appimage = instance / "QQ-50969_NapCat-v4.18.19-amd64.AppImage"
    appimage.write_bytes(b"#!fake-appimage")
    appimage.chmod(0o755)

    captured: dict[str, Any] = {}

    def fake_popen(command: list[str], **kwargs: Any) -> Any:
        captured["command"] = command
        captured["cwd"] = kwargs.get("cwd")
        captured["env"] = kwargs.get("env")

        class FakeProc:
            pid = 4242
            returncode: int | None = None

            def poll(self) -> int | None:
                return None

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            def wait(self, timeout: float | None = None) -> int | None:
                return None

        return FakeProc()

    monkeypatch.setattr(gw_mod.subprocess, "Popen", fake_popen)
    # the terminate path calls pgrep/kill after the wait times out; fake
    # subprocess.run so the test does not touch the real process table.
    # Also make the readiness wait fail fast without a real HTTP server.
    monkeypatch.setattr(
        NapCatProvisioner,
        "_wait_http_port",
        lambda self, port, wait_seconds=2.0: _async_false(),  # pyright: ignore[reportUnknownLambdaType,reportUnknownArgumentType]
    )
    # memory check must pass; shrink the readiness window so the test
    # does not sit through the full 30s timeout
    monkeypatch.setattr(gw_mod.subprocess, "run", _fake_run)
    monkeypatch.setattr(gw_mod, "_available_memory_mb", lambda: 4096.0)
    monkeypatch.setattr(gw_mod, "_READY_TIMEOUT", 3.0)

    prov = NapCatProvisioner()
    # fake a node runtime so the preflight passes
    try:
        await prov.start("A-Bot-NapCat-5baf4a", {"port": "39999"})
    except RuntimeError as exc:
        # start will time out (no real gateway); the launch itself is
        # what we assert on
        assert "did not answer" in str(exc) or "started" in str(exc)
    command = captured["command"]
    config = json.loads((instance / "config/webui.json").read_text("utf-8"))
    assert captured["env"]["NAPCAT_WEBUI_PREFERRED_PORT"] == str(config["port"])
    assert command[0] == "xvfb-run"
    # the AppImage path must be absolute — a relative path would
    # double-prefix against the child's cwd and fail with 'not found'
    appimage_arg = command[2]
    assert Path(appimage_arg).is_absolute()
    assert appimage_arg.endswith(".AppImage")
    # extract-and-run bypasses FUSE, which containers/VMs cannot modprobe
    assert "--appimage-extract-and-run" in command
    assert captured["cwd"] == str(instance.resolve())
    profile = instance.resolve() / "profile"
    assert Path(captured["env"]["HOME"]) == profile
    assert Path(captured["env"]["USERPROFILE"]) == profile


def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args[0] if args else [], 0, stdout="", stderr="")


async def _async_false() -> bool:
    return False


@pytest.mark.asyncio
async def test_local_gateway_connections_ignore_system_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from mailflow.config import NotifierConfig
    from mailflow.i18n import I18n
    from mailflow_notify_onebot.plugin import OneBotNotifier
    from mailflow_tui.notifications import NotifierProbe

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.test:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:8080")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.example.test:8080")
    monkeypatch.setenv("NO_PROXY", "")

    class LocalTransport(httpx.AsyncBaseTransport):
        def __init__(self, **kwargs: Any) -> None:
            self.proxy = kwargs.get("proxy")

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if self.proxy is not None:
                raise httpx.ConnectError("proxy cannot reach this host", request=request)
            assert request.url.host == "127.0.0.1"
            return httpx.Response(
                200, json={"status": "ok", "retcode": 0, "data": {"user_id": 12345}}
            )

    monkeypatch.setattr("httpx._client.AsyncHTTPTransport", LocalTransport)
    provisioner = NapCatProvisioner()
    assert await provisioner._probe_uin("local") == "12345"  # pyright: ignore[reportPrivateUsage]
    assert await provisioner._wait_http("local", wait_seconds=0.01)  # pyright: ignore[reportPrivateUsage]
    assert await provisioner._wait_http_port(6099, wait_seconds=0.01)  # pyright: ignore[reportPrivateUsage]
    options = {"http_url": "http://127.0.0.1:3327", "targets": ["group:12345"]}
    assert "12345" in await NotifierProbe.probe("onebot", options, I18n("en").t)
    notifier = OneBotNotifier(NotifierConfig(notifier_id="qq", provider="onebot", options=options))
    await notifier.push_text("A local notification")


def _available_command(name: str) -> str:
    return f"/bin/{name}"


def _missing_command(name: str) -> None:
    return None


@pytest.mark.parametrize("host", ["root-minimal", "sudo-new", "sudo-stopped"])
async def test_docker_setup_installs_or_starts_and_works_in_current_session(
    host: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailflow.gateway import GatewaySetupError, InstallProgress

    uid = 0 if host == "root-minimal" else 1000
    engine = client = host == "sudo-stopped"
    running = member = False
    approved: list[bool] = []
    commands: list[list[str]] = []
    passwords: list[str | None] = []
    progress = InstallProgress()

    async def confirm() -> bool:
        approved.append(True)
        return True

    def which(name: str) -> str | None:
        return None if name == "docker" and not client else f"/bin/{name}"

    def ask_password() -> str:
        return "private-sudo-password"

    async def command(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal engine, client, running, member
        commands.append(args)
        passwords.append(kwargs.get("input_text"))
        effective = shlex.split(args[-1]) if args[0] == "/bin/sg" else args
        code, output = 0, ""
        if effective[:2] == ["docker", "info"]:
            code = 0 if running and (uid == 0 or args[0] == "/bin/sg") else 1
            output = "linux" if code == 0 else ""
        elif args == ["docker", "context", "show"]:
            output = "default"
        elif args == ["sudo", "-n", "true"]:
            code = 1
        elif "--property=LoadState" in args:
            output = "loaded" if engine else "not-found"
        elif "docker.io" in args:
            engine = True
            client = host != "root-minimal"
        elif "docker-cli" in args:
            client = True
        elif "enable" in args:
            running = True
        elif "usermod" in args:
            member = True
        return subprocess.CompletedProcess(args, code, output, "")

    monkeypatch.setattr(archive_mod.shutil, "which", which)
    distribution = {
        "root-minimal": {"ID": "debian"},
        "sudo-new": {"ID": "ubuntu"},
        "sudo-stopped": {"ID": "guest", "ID_LIKE": "debian"},
    }[host]
    monkeypatch.setattr(archive_mod.platform, "freedesktop_os_release", lambda: distribution)
    monkeypatch.setattr(archive_mod, "_linux_user", lambda: (uid, "actual-login-user"))
    monkeypatch.setattr(archive_mod, "_pending_group_access", lambda: member)
    monkeypatch.setattr(archive_mod, "run_command", command)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    with pytest.raises(GatewaySetupError):
        await archive_mod.require_docker()  # Startup never installs system software.
    options = {
        "_confirm_docker_setup": confirm,
        "_ask_sudo_password": ask_password,
        "_progress": progress,
    }
    await archive_mod.require_docker(options)
    assert approved == [True] and running and client
    assert any("docker.io" in args for args in commands) == (host != "sudo-stopped")
    assert any("docker-cli" in args for args in commands) == (host == "root-minimal")
    if uid:
        assert member and any(
            args[-3:] == ["-aG", "docker", "actual-login-user"] for args in commands
        )
        assert "private-sudo-password\n" in passwords
        original = ["docker", "load", "--input", "/tmp/path with spaces/archive.tar"]
        assert shlex.split(archive_mod.docker_command(original)[-1]) == original
    assert all("private-sudo-password" not in str(args) for args in commands)
    assert all(not set(args).intersection({"remove", "restart", "stop"}) for args in commands)
    assert progress.message.startswith("gateway.napcat_docker_")
    before = len(commands)
    await archive_mod.require_docker(options)
    assert approved == [True] and len(commands) == before + 1


async def test_docker_setup_decline_failure_and_cancel_do_not_start_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mailflow.gateway import GatewaySetupError

    async def check(outcome: str) -> None:
        with monkeypatch.context() as patch:
            commands: list[list[str]] = []
            entered = asyncio.Event()

            async def confirm() -> bool:
                return outcome != "decline"

            async def command(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
                commands.append(args)
                if args[:2] == ["docker", "info"]:
                    return subprocess.CompletedProcess(args, 1, "", "fake Docker unavailable")
                if args == ["docker", "context", "show"]:
                    return subprocess.CompletedProcess(args, 0, "remote-context", "")
                if "apt-get" in args:
                    if outcome == "cancel":
                        entered.set()
                        await asyncio.Event().wait()
                    return subprocess.CompletedProcess(
                        args,
                        1 if outcome == "install-failed" else 0,
                        "package dependency information",
                        "fake package failure" if outcome == "install-failed" else "",
                    )
                if "systemctl" in args and "enable" in args:
                    return subprocess.CompletedProcess(args, 1, "", "Docker service failed")
                if "journalctl" in args:
                    return subprocess.CompletedProcess(
                        args, 0, "fake daemon cause: overlay filesystem unavailable", ""
                    )
                return subprocess.CompletedProcess(args, 0, "not-found", "")

            def which(name: str) -> str | None:
                return None if name == "docker" and outcome != "saved-context" else f"/bin/{name}"

            patch.setattr(archive_mod.shutil, "which", which)
            patch.setattr(
                archive_mod.platform,
                "freedesktop_os_release",
                lambda: {"ID": "fedora" if outcome == "unsupported" else "debian"},
            )
            patch.setattr(archive_mod, "_linux_user", lambda: (0, "root"))
            patch.setattr(archive_mod, "run_command", command)
            patch.setenv(
                "DOCKER_HOST", "tcp://other-host" if outcome == "custom-connection" else ""
            )
            patch.delenv("DOCKER_CONTEXT", raising=False)
            task = asyncio.create_task(
                archive_mod.require_docker({"_confirm_docker_setup": confirm})
            )
            if outcome == "cancel":
                await asyncio.wait_for(entered.wait(), timeout=1)
                task.cancel()
            if outcome in {"decline", "cancel"}:
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(GatewaySetupError) as error:
                    await task
                expected = {
                    "unsupported": "unsupported",
                    "custom-connection": "context",
                    "saved-context": "context",
                    "install-failed": "installing_failed",
                    "start-failed": "starting_failed",
                }[outcome]
                assert error.value.code == f"gateway.napcat_docker_{expected}"
                if outcome == "install-failed":
                    assert "fake package failure" in error.value.detail
                    assert "package dependency information" in error.value.detail
                if outcome == "start-failed":
                    assert "overlay filesystem unavailable" in error.value.detail
            assert not any(
                set(args).intersection(
                    {"usermod", "run"}
                    if outcome == "start-failed"
                    else {"enable", "usermod", "run"}
                )
                for args in commands
            )
            if outcome in {"decline", "unsupported", "custom-connection"}:
                assert commands == []

    for outcome in (
        "decline",
        "unsupported",
        "custom-connection",
        "saved-context",
        "install-failed",
        "start-failed",
        "cancel",
    ):
        await check(outcome)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host,store",
    [("windows", ""), ("x86_64", "classic"), ("x86_64", "containerd"), ("aarch64", "containerd")],
)
async def test_default_archive_installs_without_url_and_rejects_corruption(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: str, store: str
) -> None:
    from mailflow.gateway import GatewaySetupError

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gw_mod, "_IS_WINDOWS", host == "windows")
    monkeypatch.setattr(archive_mod.platform, "machine", lambda: host)
    monkeypatch.setattr(archive_mod.shutil, "which", _available_command)
    config_id = "sha256:" + "a" * 64
    image = "sha256:" + ("b" if store == "containerd" else "a") * 64
    tag = "mlikiowa/napcat-docker:v4.18.42"
    tagged = store == "containerd" and host == "x86_64"
    payload = io.BytesIO()
    if host == "windows":
        with zipfile.ZipFile(payload, "w") as shell:
            shell.writestr("napcat.mjs", "// fake Shell entry")
            shell.writestr("config/onebot11.json", "default gateway configuration")
    else:
        config_path = "a" * 64 + ".json" if store == "classic" else "blobs/sha256/" + "a" * 64
        manifest = json.dumps(
            [{"Config": config_path, "RepoTags": [tag] if tagged else []}]
        ).encode()
        with tarfile.open(fileobj=payload, mode="w") as image_archive:
            member = tarfile.TarInfo("manifest.json")
            member.size = len(manifest)
            image_archive.addfile(member, io.BytesIO(manifest))
            if store == "containerd":
                index = json.dumps({"manifests": [{"digest": image}]}).encode()
                member = tarfile.TarInfo("index.json")
                member.size = len(index)
                image_archive.addfile(member, io.BytesIO(index))
    contents = payload.getvalue()
    digest = hashlib.sha256(contents).hexdigest()
    monkeypatch.setattr(gw_mod, "SHELL_SHA256", digest)
    monkeypatch.setattr(archive_mod, "_LINUX_ASSETS", {"amd64": digest, "arm64": digest})
    downloads: list[str] = []
    loaded = False

    async def docker(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal loaded
        if command[1] == "load":
            loaded = True
            output = f"Loaded image: {tag}\n" if tagged else f"Loaded image ID: {image}\n"
            return subprocess.CompletedProcess(command, 0, output, "")
        if command[1:3] == ["image", "inspect"]:
            reference = command[-1]
            if loaded and reference in {tag, image}:
                return subprocess.CompletedProcess(command, 0, image + "\n", "")
            return subprocess.CompletedProcess(command, 1, "", f"Error: No such image: {reference}")
        return subprocess.CompletedProcess(command, 0, "linux\n", "")

    def download(url: str, destination: Path, progress: Any = None, **kwargs: Any) -> None:
        downloads.append(url)
        destination.write_bytes(contents)

    monkeypatch.setattr(archive_mod, "run_command", docker)
    monkeypatch.setattr(NapCatProvisioner, "_download", staticmethod(download))
    provisioner = NapCatProvisioner()
    target = _instance_dir("archive")
    config = target / "config" / "onebot11.json"
    config.parent.mkdir(parents=True)
    config.write_text("saved gateway configuration", encoding="utf-8")
    login = target / "profile" / "saved-login"
    login.parent.mkdir(parents=True)
    login.write_text("keep", encoding="utf-8")
    await provisioner.install("archive", {})
    assert config.read_text("utf-8") == "saved gateway configuration"
    assert login.read_text("utf-8") == "keep"
    if host == "windows":
        assert downloads == [archive_mod.SHELL_URL]
        assert (target / "napcat.mjs").read_text("utf-8") == "// fake Shell entry"
    else:
        architecture = "amd64" if host == "x86_64" else "arm64"
        assert downloads == [
            f"{archive_mod.DOWNLOAD_ROOT}/napcat-docker-v4.18.42-{architecture}.tar"
        ]
        assert archive_mod.docker_image(target) == image
        if store == "containerd":
            assert image != config_id
        assert (
            json.loads((target / "docker-image.json").read_text("utf-8"))["source"]
            == archive_mod.RELEASE_URL
        )

    await provisioner.install("archive", {})
    assert len(downloads) == 1 and login.read_text("utf-8") == "keep"
    assert not list(target.glob("*.zip")) and not list(target.glob("*.tar"))

    if host == "windows":
        (target / "napcat.mjs").write_text("broken entry", encoding="utf-8")
    await provisioner.install("archive", {"_reinstall": True})
    assert len(downloads) == 2
    assert config.read_text("utf-8") == "saved gateway configuration"
    assert login.read_text("utf-8") == "keep"
    if host == "windows":
        assert (target / "napcat.mjs").read_text("utf-8") == "// fake Shell entry"

    if host != "windows":
        loaded = False  # A pruned Docker image is restored without deleting login data.
        await provisioner.install("archive", {})
        assert len(downloads) == 3 and login.read_text("utf-8") == "keep"
        monkeypatch.setattr(archive_mod.shutil, "which", _missing_command)
        with pytest.raises(GatewaySetupError) as missing:
            await provisioner.install("no-docker", {})
        assert missing.value.code == "gateway.napcat_docker_required"
        assert len(downloads) == 3
        monkeypatch.setattr(archive_mod.shutil, "which", _available_command)

    contents = b"corrupt archive"
    with pytest.raises(GatewaySetupError) as failed_repair:
        await provisioner.install("archive", {"_reinstall": True})
    assert failed_repair.value.code == "gateway.napcat_checksum"
    assert config.read_text("utf-8") == "saved gateway configuration"
    assert login.read_text("utf-8") == "keep"
    if host == "windows":
        assert (target / "napcat.mjs").read_text("utf-8") == "// fake Shell entry"
    else:
        assert archive_mod.docker_image(target) == image
    with pytest.raises(GatewaySetupError) as corrupt:
        await provisioner.install("corrupt", {})
    assert corrupt.value.code == "gateway.napcat_checksum"
    bad_target = _instance_dir("corrupt")
    assert not archive_mod.docker_image(bad_target) and not (bad_target / "napcat.mjs").exists()
    assert not list(bad_target.glob("*.part")) and not list(bad_target.glob("*.zip"))
    assert not list(bad_target.glob("*.tar"))


async def test_image_import_failure_distinguishes_load_from_verification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from mailflow.gateway import GatewaySetupError

    archive = tmp_path / "NapCat archive.tar"
    manifest = json.dumps(
        [{"Config": "a" * 64 + ".json", "RepoTags": ["mlikiowa/napcat-docker:v4.18.42"]}]
    ).encode()
    with tarfile.open(archive, "w") as payload:
        member = tarfile.TarInfo("manifest.json")
        member.size = len(manifest)
        payload.addfile(member, io.BytesIO(manifest))

    async def check(failure: str) -> None:
        async def docker(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if command[1] == "load":
                return subprocess.CompletedProcess(
                    command,
                    1 if failure == "load" else 0,
                    "" if failure == "load" else "Loaded image: mlikiowa/napcat-docker:v4.18.42\n",
                    "No space left on device" if failure == "load" else "",
                )
            return subprocess.CompletedProcess(command, 1, "", "permission denied accessing Docker")

        monkeypatch.setattr(archive_mod, "run_command", docker)
        with pytest.raises(GatewaySetupError) as failed:
            await archive_mod.load_image(archive)
        assert (
            failed.value.code
            == f"gateway.napcat_docker_{'load' if failure == 'load' else 'verify'}_failed"
        )
        assert (
            "No space left on device" if failure == "load" else "permission denied accessing Docker"
        ) in failed.value.detail
        assert "Loaded image:" not in failed.value.detail

    for failure in ("load", "verify"):
        await check(failure)


@pytest.mark.asyncio
async def test_archive_container_stop_and_cancel_keep_login_and_other_containers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(archive_mod.shutil, "which", _available_command)
    image = "sha256:" + "a" * 64
    containers = {"mailflow-napcat-unrelated": "other-owner"}
    container_targets: dict[str, Path] = {
        "mailflow-napcat-unrelated": tmp_path / "another-instance"
    }
    monkeypatch.setattr(
        gw_mod, "_available_memory_mb", lambda: 512.0 if len(containers) > 1 else 4096.0
    )
    commands: list[list[str]] = []
    waiting = asyncio.Event()
    cancel_boot = False
    active_webui_port = 0
    configured_webui_port = 0
    requested_webui_ports: list[int | None] = []
    logged_in = False
    pending_log: Path | None = None
    client_type = httpx.AsyncClient

    def http_response(request: httpx.Request) -> httpx.Response:
        if request.url.port == 39999 and logged_in:
            return httpx.Response(
                200, json={"status": "ok", "retcode": 0, "data": {"user_id": 123456}}
            )
        requested_webui_ports.append(request.url.port)
        if request.url.port != active_webui_port:
            raise httpx.ConnectError("old WebUI port is closed", request=request)
        if request.url.path == "/api/auth/login":
            return httpx.Response(
                200, json={"code": 0, "data": {"Credential": f"session-{active_webui_port}"}}
            )
        assert request.headers["Authorization"] == f"Bearer session-{active_webui_port}"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"isLogin": logged_in, "qrcodeurl": "https://qq.example.test/login"},
            },
        )

    def http_client(**kwargs: Any) -> httpx.AsyncClient:
        return client_type(**kwargs, transport=httpx.MockTransport(http_response))

    monkeypatch.setattr(gw_mod.httpx, "AsyncClient", http_client)

    def announce_port(log_file: Path) -> None:
        with log_file.open("ab") as handle:
            handle.write(
                (
                    f"[NapCat] [WebUi] WebUi User Panel Url: http://127.0.0.1:{active_webui_port}/webui?token=private-token\n"
                ).encode()
            )

    async def docker(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[1] == "ps":
            return subprocess.CompletedProcess(command, 0, "\n".join(containers), "")
        if command[1:3] == ["container", "inspect"]:
            details = [
                {
                    "Id": name,
                    "Name": "/" + name,
                    "Config": {"Labels": {"io.mailflow.napcat.owner": containers[name]}},
                    "Mounts": [
                        {"Source": str(container_targets[name] / local), "Destination": remote}
                        for local, remote in (
                            ("config", "/app/napcat/config"),
                            ("profile/.config/QQ", "/app/.config/QQ"),
                        )
                    ],
                }
                for name in command[3:]
            ]
            return subprocess.CompletedProcess(command, 0, json.dumps(details), "")
        if command[1:3] == ["rm", "--force"]:
            for name in command[3:]:
                containers.pop(name)
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.CompletedProcess(command, 0, "linux\n", "")

    class Process:
        pid = 4242
        returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

    def launch(command: list[str], **kwargs: Any) -> Any:
        nonlocal active_webui_port, configured_webui_port, pending_log
        commands.append(command)
        name = command[command.index("--name") + 1]
        owner = command[command.index("--label") + 1].split("=", 1)[1]
        target = Path(kwargs["cwd"])
        assert not any(container_targets[item] == target for item in containers), (
            "Previous NapCat container still owns this login profile"
        )
        containers[name] = owner
        container_targets[name] = target
        assert kwargs["env"].get("HOME") != str(_instance_dir("normal") / "profile")
        config = json.loads((Path(kwargs["cwd"]) / "config" / "webui.json").read_text("utf-8"))
        # NapCat can select another free port on restart without updating its
        # configuration file. Its own startup output contains the actual port.
        configured_webui_port = config["port"]
        container_env = dict(
            command[index + 1].split("=", 1)
            for index, argument in enumerate(command[:-1])
            if argument == "--env"
        )
        # The archived image can supply its own preferred WebUI port. NapCat
        # tries that before webui.json, so the launcher must pass our port.
        active_webui_port = int(container_env.get("NAPCAT_WEBUI_PREFERRED_PORT", "6099"))
        active_webui_port += 7 if len(commands) > 1 else 0
        log_file = Path(kwargs["cwd"]) / "napcat.log"
        if len(commands) == 2:
            pending_log = log_file
        else:
            announce_port(log_file)
        return Process()

    def subprocess_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[1] == "ps":
            owner = command[-1].split("=", 2)[-1]
            owned = "\n".join(name for name, token in containers.items() if token == owner)
            return subprocess.CompletedProcess(command, 0, owned, "")
        assert command[1:3] == ["rm", "--force"]
        containers.pop(command[-1])
        return subprocess.CompletedProcess(command, 0, "", "")

    def terminate(process: Process, **kwargs: Any) -> None:
        process.returncode = 0

    def memory_usage(pid: int) -> float:
        return 0.0

    class Bridge:
        def __init__(
            self, instance_id: str, port: int, bot_url: str, onebot_url: str, token: str = ""
        ) -> None:
            self.url = f"http://127.0.0.1:{port}/onebot/event"
            self.onebot_url = onebot_url
            self.bot_url = bot_url
            self.token = token
            self.running = False

        async def start(self) -> None:
            self.running = True

        async def stop(self) -> None:
            self.running = False

        def matches_connection(self, bot_url: str, token: str) -> bool:
            return self.bot_url == bot_url and self.token == token

    async def port_ready(port: int, wait_seconds: float = 2.0) -> bool:
        nonlocal pending_log
        if port in {39999, 39998}:
            return False
        if cancel_boot:
            waiting.set()
            await asyncio.Event().wait()
        if pending_log is not None:
            # While the new process is booting, yesterday's address must not
            # override its configured port. The real listener appears later.
            assert port == configured_webui_port
            announce_port(pending_log)
            pending_log = None
            return False
        return port == active_webui_port

    monkeypatch.setattr(archive_mod, "run_command", docker)
    monkeypatch.setattr(archive_mod, "terminate_process", terminate)
    monkeypatch.setattr(gw_mod.subprocess, "Popen", launch)
    monkeypatch.setattr(gw_mod.subprocess, "run", subprocess_run)
    monkeypatch.setattr(gw_mod, "_OneBotEventBridge", Bridge)
    monkeypatch.setattr(gw_mod, "_tree_rss_mb", memory_usage)
    provisioner = NapCatProvisioner()
    monkeypatch.setattr(provisioner, "_wait_http_port", port_ready)
    for index, instance_id in enumerate(("normal", "cancelled")):
        target = _instance_dir(instance_id)
        target.mkdir(parents=True)
        (target / "docker-image.json").write_text(json.dumps({"image": image}), encoding="utf-8")
        login = target / "profile" / ".config" / "QQ" / "saved-login"
        login.parent.mkdir(parents=True)
        login.write_text("keep", encoding="utf-8")
        webui_file = target / "config" / "webui.json"
        webui_file.parent.mkdir()
        webui_file.write_text(
            json.dumps(
                {
                    "port": 6199 + index,
                    "token": "saved-webui-token",
                    "autoLoginAccount": "123456",
                    "enable2FA": True,
                }
            ),
            encoding="utf-8",
        )
        options = {
            "http_url": f"http://127.0.0.1:{39999 - index}",
            "bot_url": "http://127.0.0.1:18789/bot/message",
        }
        if instance_id == "normal":
            result = await provisioner.start(instance_id, options)
            assert result.endpoint == "http://127.0.0.1:39999"
            assert result.status == "starting"
            assert base64.b64decode(await provisioner.qr(instance_id)).startswith(b"\x89PNG")
            assert requested_webui_ports[-1] == 6199
            # A late WebUI restart must invalidate the old login credential.
            active_webui_port += 1
            announce_port(target / "napcat.log")
            # A busy QQ startup can emit more than a log-tail window before
            # the next QR poll; its listener announcement still belongs to
            # this launch and must not be lost.
            with (target / "napcat.log").open("ab") as handle:
                handle.write(b"QQ startup output\n" * 5000)
            assert base64.b64decode(await provisioner.qr(instance_id)).startswith(b"\x89PNG")
            logged_in = True
            assert await provisioner.qr(instance_id) == "__MAILFLOW_LOGGED_IN__"
            assert (await provisioner.status(instance_id)).status == "running"
            # After a host crash, the foreground Docker client is gone but its
            # container may remain. Recover by persisted Docker ownership.
            provisioner = NapCatProvisioner()
            monkeypatch.setattr(provisioner, "_wait_http_port", port_ready)
            logged_in = False
            result = await provisioner.start(instance_id, options)
            assert result.endpoint == "http://127.0.0.1:39999"
            assert result.status == "starting"
            assert base64.b64decode(await provisioner.qr(instance_id)).startswith(b"\x89PNG")
            logged_in = True
            assert await provisioner.qr(instance_id) == "__MAILFLOW_LOGGED_IN__"
            state = await provisioner.status(instance_id)
            assert state.status == "running" and state.endpoint == options["http_url"]
            active_bridge = await provisioner.ensure_bridge(instance_id, options)
            assert isinstance(active_bridge, Bridge) and active_bridge.running
            assert active_bridge.onebot_url == state.endpoint
            account = json.loads((target / "config/onebot11_123456.json").read_text("utf-8"))
            assert account["network"]["httpServers"][0]["port"] == 39999
            assert account["network"]["httpClients"][0]["url"] == active_bridge.url
            await provisioner.stop(instance_id)
            await provisioner.stop(instance_id)
        else:
            cancel_boot = True
            task = asyncio.create_task(provisioner.start(instance_id, options))
            await asyncio.wait_for(waiting.wait(), timeout=3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert login.read_text("utf-8") == "keep"
        webui = json.loads(webui_file.read_text("utf-8"))
        assert webui["token"] == "saved-webui-token"
        assert webui["autoLoginAccount"] == "123456" and webui["enable2FA"] is True
        config = json.loads((target / "config" / "onebot11.json").read_text("utf-8"))
        assert config["network"]["httpServers"][0]["host"] == "127.0.0.1"
        assert config["network"]["httpClients"][0]["url"].endswith("/onebot/event")
        assert containers == {"mailflow-napcat-unrelated": "other-owner"}
    assert len(commands) == 3
    for command in commands:
        assert command[0:2] == ["docker", "run"] and command[-1] == image
        assert "--network=host" in command and "--pull=never" in command
        assert "NAPCAT_WORKDIR=/app/napcat" in command
        assert any("dst=/app/.config/QQ" in arg for arg in command)


@pytest.mark.asyncio
async def test_explicit_source_and_existing_payload_remain_usable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Custom AppImages, older Shell layouts and saved login data still work."""
    from mailflow.errors import error_text
    from mailflow.i18n import I18n

    monkeypatch.chdir(tmp_path)
    instance = _instance_dir("A-Bot-NapCat-5baf4a")  # pyright: ignore[reportPrivateUsage]
    downloads: dict[str, Path] = {}

    def fake_download(url: str, destination: Path, progress: Any = None, **kw: Any) -> None:
        downloads[url] = destination
        destination.write_bytes(b"#!fake-appimage")

    monkeypatch.setattr(NapCatProvisioner, "_download", staticmethod(fake_download))
    prov = NapCatProvisioner()

    # the runtime preflight checks xvfb-run/fusermount with shutil.which
    def _fake_which(name: str) -> str:
        return f"/usr/bin/{name}"

    monkeypatch.setattr(gw_mod.shutil, "which", _fake_which)

    def interrupted(url: str, destination: Path, progress: Any = None, **kw: Any) -> None:
        destination.write_bytes(b"incomplete")
        raise ConnectionError("download interrupted")

    monkeypatch.setattr(NapCatProvisioner, "_download", staticmethod(interrupted))
    with pytest.raises(ConnectionError):
        await prov.install(
            "A-Bot-NapCat-5baf4a", {"napcat_appimage_url": "https://example.test/napcat.AppImage"}
        )
    assert not list(instance.glob("*.AppImage")) and not list(instance.glob("*.part"))
    monkeypatch.setattr(NapCatProvisioner, "_download", staticmethod(fake_download))
    await prov.install(
        "A-Bot-NapCat-5baf4a", {"napcat_appimage_url": "https://example.test/napcat.AppImage"}
    )
    assert list(downloads) == ["https://example.test/napcat.AppImage"]
    appimage = instance / "NapCat.AppImage"
    assert appimage.exists()
    await prov.install("A-Bot-NapCat-5baf4a", {})
    assert len(downloads) == 1 and appimage.read_bytes() == b"#!fake-appimage"

    # Older Windows Shell layouts are still usable; no new package is needed.
    monkeypatch.setattr(gw_mod, "_IS_WINDOWS", True)
    legacy_entry = instance / "main.js"
    legacy_entry.write_text("// existing installation", encoding="utf-8")
    await prov.install("A-Bot-NapCat-5baf4a", {})
    assert len(downloads) == 1
    assert prov._find_entry(instance, "A-Bot-NapCat-5baf4a") == legacy_entry.resolve()  # pyright: ignore[reportPrivateUsage]

    from mailflow.gateway import GatewayNotInstalledError

    with pytest.raises(GatewayNotInstalledError) as missing:
        await prov.start("missing-installation", {})
    for language in ("en", "zh-CN"):
        translator = I18n(language)
        assert error_text(missing.value, translator.t) == translator.t(
            "gateway.napcat_missing", directory=str(_instance_dir("missing-installation").resolve())
        )
    assert len(downloads) == 1 and legacy_entry.read_text("utf-8") == "// existing installation"


@pytest.mark.asyncio
async def test_qr_fresh_keeps_waiting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Saved accounts can leave NapCat idle until QR login is requested."""
    monkeypatch.chdir(tmp_path)
    instance_id = "A-Bot-NapCat-5baf4a"
    instance = _instance_dir(instance_id)
    (instance / "cache").mkdir(parents=True, exist_ok=True)
    (instance / "config").mkdir()
    (instance / "config" / "webui.json").write_text(
        json.dumps({"port": 6099, "token": "webui-secret"}), encoding="utf-8"
    )
    qr_file = instance / "cache" / "qrcode.png"
    qr_file.write_bytes(b"expired QR" * 40)
    prov = NapCatProvisioner()
    prov._webui_ports[instance_id] = 6099  # pyright: ignore[reportPrivateUsage]
    requests: list[str] = []
    client_type = httpx.AsyncClient
    login_state: dict[str, Any] = {
        "isLogin": False,
        "loginPhase": "generating_qrcode",
        "qrcodeurl": "",
    }

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.port != 6099:
            if login_state.get("isLogin"):
                return httpx.Response(200, json={"retcode": 0, "data": {"user_id": 123456}})
            raise httpx.ConnectError("OneBot only starts after login", request=request)
        if request.url.path == "/api/auth/login":
            assert json.loads(request.content) == {
                "hash": hashlib.sha256(b"webui-secret.napcat").hexdigest()
            }
            return httpx.Response(200, json={"code": 0, "data": {"Credential": "session"}})
        assert request.headers["Authorization"] == "Bearer session"
        if request.url.path == "/api/QQLogin/RefreshQRcode":
            return httpx.Response(200, json={"code": 0, "data": {"qrcodeurl": ""}})
        assert request.url.path == "/api/QQLogin/CheckLoginStatus"
        return httpx.Response(200, json={"code": 0, "data": login_state})

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return client_type(**kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(gw_mod.httpx, "AsyncClient", client)
    assert await prov.qr(instance_id) == ""
    assert "/api/QQLogin/RefreshQRcode" not in requests
    login_state["loginPhase"] = "idle"
    assert await prov.qr(instance_id) == ""
    assert await prov.qr(instance_id) == ""
    assert requests.count("/api/QQLogin/RefreshQRcode") == 1
    login_state.update(
        qrcodeurl="https://qq.example.test/scan?token=login-secret",
        loginPhase="waiting_qrcode",
        isOffline=True,
    )
    result = await prov.qr(instance_id)
    assert result != "__MAILFLOW_LOGGED_IN__"
    assert base64.b64decode(result).startswith(b"\x89PNG\r\n\x1a\n")
    from mailflow_tui.gateway_guide import _ascii_qr

    rendered = _ascii_qr(result)
    assert len(rendered.splitlines()) > 10 and "qr payload" not in rendered
    assert "login-secret" not in rendered
    assert requests.count("/api/QQLogin/RefreshQRcode") == 1
    assert requests.count("/api/auth/login") == 1
    login_state.update(qrcodeurl="", qrLoginAccepted=True, loginPhase="initializing")
    assert await prov.qr(instance_id) == ""
    assert requests.count("/api/QQLogin/RefreshQRcode") == 1
    login_state.update(isLogin=True, coreReady=False)
    assert await prov.qr(instance_id) == ""
    login_state.update(coreReady=True, loginPhase="ready")
    assert await prov.qr(instance_id) == "__MAILFLOW_LOGGED_IN__"
    assert json.loads((instance / "session.json").read_text("utf-8"))["uin"] == "123456"


@pytest.mark.asyncio
async def test_qr_waits_for_generation_after_offline_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from mailflow.config import MailFlowConfig
    from mailflow.gateway import GatewayManager
    from mailflow.registry import ComponentRegistry, PluginRegistrar

    monkeypatch.chdir(tmp_path)
    connections: set[asyncio.Task[None]] = set()

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        connections.add(task)
        try:
            header = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
            path = header.split(" ")[1]
            for line in header.split("\r\n"):
                if line.lower().startswith("content-length:"):
                    await reader.readexactly(int(line.split(":", 1)[1]))
            data: dict[str, Any]
            if path == "/api/auth/login":
                data = {"Credential": "test-session"}
            elif path == "/api/QQLogin/CheckLoginStatus":
                data = {"isLogin": False, "isOffline": True, "loginError": "old session"}
            else:
                assert path == "/api/QQLogin/RefreshQRcode"
                # A real loopback server exercises HTTP read timeouts; MockTransport doesn't.
                await asyncio.sleep(3)
                data = {"qrcodeurl": "https://qq.example.test/new-login"}
            body = json.dumps({"code": 0, "data": data}).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            connections.discard(task)

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        instance = _instance_dir("qq")
        (instance / "config").mkdir(parents=True)
        (instance / "config" / "webui.json").write_text(
            json.dumps({"port": port, "token": "test-token"}), encoding="utf-8"
        )
        config = MailFlowConfig()
        registry = ComponentRegistry()
        provisioner = NapCatProvisioner()
        PluginRegistrar(registry, config, "test").add_gateway_provisioner(
            "napcat", lambda: provisioner
        )
        result = await GatewayManager(config, registry, object()).qr("napcat", "qq")
        assert not result.startswith("ERROR:"), result
        assert base64.b64decode(result).startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        server.close()
        await server.wait_closed()
        pending = list(connections)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_start_refuses_stale_process_on_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unmanaged listener must neither be adopted nor terminated."""
    monkeypatch.chdir(tmp_path)
    instance = _instance_dir("A-Bot-NapCat-5baf4a")  # pyright: ignore[reportPrivateUsage]
    instance.mkdir(parents=True, exist_ok=True)
    (instance / "QQ-50969_NapCat-v4.18.19-amd64.AppImage").write_bytes(b"x")

    monkeypatch.setattr(gw_mod, "_available_memory_mb", lambda: 4096.0)
    # the port answers HTTP but no process is in _processes -> stale
    monkeypatch.setattr(
        NapCatProvisioner,
        "_wait_http_port",
        lambda self, port, wait_seconds=2.0: _async_true(),  # pyright: ignore[reportUnknownLambdaType,reportUnknownArgumentType]
    )
    prov = NapCatProvisioner()
    with pytest.raises(RuntimeError, match="still in use"):
        await prov.start("A-Bot-NapCat-5baf4a", {"port": "39999"})


@pytest.mark.asyncio
async def test_qr_clears_cached_uin_when_logged_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """After logout the login probe no longer sees a session: the cached
    QQ number must be dropped so state never shows a phantom login."""
    monkeypatch.chdir(tmp_path)
    instance = _instance_dir("A-Bot-NapCat-5baf4a")  # pyright: ignore[reportPrivateUsage]
    (instance / "cache").mkdir(parents=True, exist_ok=True)
    (instance / "cache" / "qrcode.png").write_bytes(b"y" * 200)

    prov = NapCatProvisioner()
    prov._uins["A-Bot-NapCat-5baf4a"] = "404291187"  # pyright: ignore[reportPrivateUsage]

    # HTTP success with a rejected business result and a stale cached identity
    # must not report a successful login.
    client_type = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"retcode": 100, "data": {"user_id": 404291187}})
    )

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return client_type(**kwargs, transport=transport)

    monkeypatch.setattr(gw_mod.httpx, "AsyncClient", client)

    result = await prov.qr("A-Bot-NapCat-5baf4a")
    assert result != "__MAILFLOW_LOGGED_IN__"
    assert result  # QR payload returned
    assert "A-Bot-NapCat-5baf4a" not in prov._uins  # pyright: ignore[reportPrivateUsage]


async def test_qr_authentication_failure_and_cancel_can_recover(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from mailflow.config import MailFlowConfig
    from mailflow.gateway import GatewayManager
    from mailflow.i18n import I18n
    from mailflow.registry import ComponentRegistry, PluginRegistrar

    monkeypatch.chdir(tmp_path)
    instance = _instance_dir("qq")
    (instance / "config").mkdir(parents=True)
    (instance / "config" / "webui.json").write_text(
        json.dumps({"port": 6099, "token": "private-webui-token"}), encoding="utf-8"
    )
    config = MailFlowConfig()
    registry = ComponentRegistry()
    provisioner = NapCatProvisioner()
    PluginRegistrar(registry, config, "test").add_gateway_provisioner("napcat", lambda: provisioner)
    manager = GatewayManager(config, registry, object())
    failure = "auth"
    login_state: dict[str, Any] = {"isLogin": False}
    rejections = {
        "qr_not_ready": "QRCode Refresh Error: QQ 未接受二维码刷新请求",
        "qr_generation_timeout": "QRCode Refresh Error: 二维码刷新超时：QQ 登录服务未返回新的二维码",
        "qr_restarting": "QRCode Refresh Error: QQ_LOGIN_SERVICE_RESTARTING",
        "qr_already_logged_in": "QQ Is Logined",
        "qr_request_failed": (
            "request rejected credential=private-credential password=private-password "
            "private-webui-token https://qq.example.test/?ticket=private-qr-secret"
        ),
    }
    refreshing = asyncio.Event()
    client_type = httpx.AsyncClient

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/get_login_info":
            if failure == "login_race":
                return httpx.Response(200, json={"retcode": 0, "data": {"user_id": 123456}})
            return httpx.Response(503)
        assert request.url.port == 6099
        if failure == "connect":
            raise httpx.ConnectError("private-detail", request=request)
        if failure == "timeout":
            raise httpx.ReadTimeout("private-detail", request=request)
        if failure == "http_error":
            return httpx.Response(502)
        if request.url.path == "/api/auth/login":
            return httpx.Response(
                200, json={"code": 0, "data": {"Credential": "private-credential"}}
            )
        if failure == "auth":
            # A successful HTTP request is not a successful WebUI login.
            return httpx.Response(200, json={"code": -1, "message": "Unauthorized"})
        if request.url.path.endswith("CheckLoginStatus"):
            return httpx.Response(200, json={"code": 0, "data": login_state})
        assert request.url.path.endswith("RefreshQRcode")
        if failure == "login_race":
            return httpx.Response(200, json={"code": -1, "message": "QQ Is Logined"})
        if failure in rejections:
            # NapCat leaves this phase set when its native QR callback throws.
            login_state["loginPhase"] = "generating_qrcode"
            return httpx.Response(200, json={"code": -1, "message": rejections[failure]})
        if failure == "qr_race":
            login_state.update(
                qrcodeurl="https://qq.example.test/new-qr", loginPhase="waiting_qrcode"
            )
            return httpx.Response(
                200, json={"code": -1, "message": rejections["qr_generation_timeout"]}
            )
        if failure == "qr_timeout":
            raise httpx.ReadTimeout("private-detail", request=request)
        if failure == "cancel":
            refreshing.set()
            await asyncio.Event().wait()
        return httpx.Response(
            200, json={"code": 0, "data": {"qrcodeurl": "https://qq.example.test/login"}}
        )

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return client_type(**kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(gw_mod.httpx, "AsyncClient", client)
    for language in ("en", "zh-CN"):
        config.general.language = language
        for failure in ("auth", "connect", "timeout", "http_error", "qr_timeout", *rejections):
            await provisioner.stop("qq")
            login_state.clear()
            login_state["isLogin"] = False
            result = await manager.qr("napcat", "qq")
            key = (
                f"gateway.napcat_{failure}"
                if failure.startswith("qr_")
                else f"gateway.napcat_webui_{failure}"
            )
            summary = I18n(language).t(key, port=6099, status=502)
            if failure in rejections:
                assert result.startswith("ERROR: " + summary)
                assert "RefreshQRcode:" in result
                if failure != "qr_request_failed":
                    assert rejections[failure] in result
            else:
                assert result == "ERROR: " + summary
            assert "private-" not in result
        # A rejected callback must not leave the next polls waiting forever.
        failure = ""
        provisioner._qr_requested_at["qq"] -= 16  # pyright: ignore[reportPrivateUsage]
        assert base64.b64decode(await provisioner.qr("qq")).startswith(b"\x89PNG")
    await provisioner.stop("qq")
    login_state.clear()
    login_state["isLogin"] = False
    failure = "qr_race"
    assert base64.b64decode(await provisioner.qr("qq")).startswith(b"\x89PNG")
    await provisioner.stop("qq")
    login_state.clear()
    login_state["isLogin"] = False
    failure = "login_race"
    assert await provisioner.qr("qq") == "__MAILFLOW_LOGGED_IN__"
    assert "/api/QQLogin/RefreshQRcode failed (ReadTimeout)" in caplog.text
    assert "private-" not in caplog.text
    await provisioner.stop("qq")
    login_state.clear()
    login_state["isLogin"] = False
    failure = "cancel"
    task = asyncio.create_task(provisioner.qr("qq"))
    await asyncio.wait_for(refreshing.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await provisioner.stop("qq")
    failure = ""
    result = await provisioner.qr("qq")
    assert base64.b64decode(result).startswith(b"\x89PNG")


async def _async_true() -> bool:
    return True


@pytest.mark.asyncio
async def test_ensure_bridge_syncs_per_account_on_healthy_poll() -> None:
    """The per-account config sync must run on EVERY healthy poll — not
    only at bridge creation. At creation time no QQ session exists (the
    user has not logged in yet), so the QQ number is only learnable after
    login; a sync that skips the existing-bridge path would never repair a
    stale per-account config and chat commands would stay dead forever."""
    import asyncio

    prov = NapCatProvisioner()

    syncs: list[str] = []

    async def _fake_sync(instance_id: str) -> bool:
        syncs.append(instance_id)
        return False

    # a REAL listening socket stands in for the live bridge: the
    # dead-port self-check must reach it, so the sync path is exercised
    import asyncio as _asyncio

    listener = await _asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    live_port = listener.sockets[0].getsockname()[1]  # pyright: ignore[reportUnknownMemberType]

    class _LiveBridge:
        port = live_port
        running = True
        _bot_url = "http://127.0.0.1:18789/bot/message"
        _token = ""

        def matches_connection(self, bot_url: str, token: str) -> bool:
            return self._bot_url == bot_url and self._token == token

    prov._bridges["napcat-1"] = cast(  # pyright: ignore[reportPrivateUsage]
        Any, _LiveBridge()
    )
    prov._sync_per_account_config = _fake_sync  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    # the sync returns False, but a fresh bridge still triggers the bounce
    # restart — mock it so the test never touches the real process table
    restarts: list[str] = []

    async def _fake_restart(iid: str, options: dict[str, Any]) -> None:
        restarts.append(iid)

    prov._restart_for_config = _fake_restart  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]

    try:
        await prov.ensure_bridge("napcat-1", {"bot_url": "http://127.0.0.1:18789/bot/message"})
        await asyncio.sleep(0.05)
        assert syncs == ["napcat-1"], (
            "healthy-poll path must run the per-account sync even when the bridge already exists"
        )
        # a healthy poll with an UNCHANGED config must not bounce the
        # child every cycle (that would restart NapCat every 60s); the
        # bounce belongs to bridge *creation* and repaired configs
        assert restarts == []
    finally:
        listener.close()


@pytest.mark.asyncio
async def test_missing_qq_runtime_libs_detects_absent_gtk(monkeypatch: pytest.MonkeyPatch) -> None:
    """The preflight reports a package when its shared library is absent
    from the ldconfig cache, so minimal containers get the apt command
    instead of a cryptic 'major.node: cannot open shared object file'."""

    def _fake_ldconfig(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args[0] if args else [],
            0,
            stdout="\n".join(
                [
                    "\tlibnss3.so => /lib/x86_64-linux-gnu/libnss3.so",
                    "\tlibgbm.so.1 => /lib/x86_64-linux-gnu/libgbm.so.1",
                    "\tlibasound.so.2 => /lib/x86_64-linux-gnu/libasound.so.2",
                ]
            ),
            stderr="",
        )

    monkeypatch.setattr(gw_mod, "_missing_qq_runtime_libs", _REAL_MISSING_LIBS)
    monkeypatch.setattr(gw_mod.subprocess, "run", _fake_ldconfig)
    missing = gw_mod._missing_qq_runtime_libs()  # pyright: ignore[reportPrivateUsage]
    assert "libgtk-3-0" in missing  # absent -> reported
    assert "libnss3" not in missing  # present -> not reported

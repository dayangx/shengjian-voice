"""One local ChatGPT registration. No API keys, other apps' accounts, or audio."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import tempfile
from threading import Lock
import time
from uuid import uuid4

from . import plan_auth as auth, plan_api as api
from .audio_cache import _dpapi, _directory, _regular

_ENTROPY = b"DayangVoice.plan.v1"
_FILE = "connection.dpapi"
_PAUSE = {"limit", "denied", "expired", "model", "invalid", "storage"}
MESSAGES = {
    "limit": "已达到订阅或应用用量上限。请管理用量，额度恢复后点「恢复使用」。",
    "denied": "此账号未授权订阅用量或暂无使用权限，请检查 ChatGPT 设置。",
    "expired": "需要重新登录 ChatGPT。请确认授权的账号。",
    "invalid": "登录验证未通过，请核对账号后重新登录。",
    "network": "无法连接 ChatGPT，请检查网络。",
    "timeout": "等待 ChatGPT 超时。",
    "browser": "无法打开系统浏览器，请检查默认浏览器设置。",
    "cancelled": "已取消连接。",
    "storage": "无法读写本机加密授权。已停用云端，请检查本机存储及 ChatGPT 设置。",
    "model": "当前模型不可用，请刷新列表后选择可用模型。",
    "incomplete": "未收到完整的 ChatGPT 结果。",
    "unsupported": "此模型暂不支持这类请求。",
    "refused": "ChatGPT 未提供结果。",
    "unavailable": "ChatGPT 暂不可用。",
}


@dataclass(frozen=True, repr=False)
class Profile:
    host: str
    session: auth.Session | None = None
    models: tuple[tuple[str, str], ...] = ()
    model: str = ""
    dictation: bool = True
    assist: bool = True
    welcomed: bool = False
    paused: str = ""

    @property
    def signed_in(self):
        return bool(self.session and self.session.access_token)

    @property
    def enabled(self):
        return self.signed_in and self.session.enabled

    def wants(self, assist):
        return self.enabled and (self.assist if assist else self.dictation)

    def uses(self, assist):
        return self.wants(assist) and not self.paused and self.model in dict(self.models)


def load() -> Profile:
    with _directory(account=True) as directory:
        if not directory:
            return Profile(uuid4().urn)
        path = directory / _FILE
        status = _regular(path)
        if not status:
            if os.path.lexists(path):
                raise OSError("invalid account file")
            return Profile(uuid4().urn)
        if status.st_size > 512 * 1024:
            raise ValueError("invalid size")
        values = json.loads(_dpapi(path.read_bytes(), decrypt=True, entropy=_ENTROPY))
        if values["session"] is not None:
            values["session"] = auth.Session(**values["session"])
        values["models"] = tuple((key, name) for key, name in values["models"])
        return Profile(**values)


def save(profile: Profile):
    data = _dpapi(json.dumps(asdict(profile)).encode(), entropy=_ENTROPY)
    with _directory(create=True, account=True) as directory:
        path = directory / _FILE
        if os.path.lexists(path) and not _regular(path):
            raise OSError("invalid account path")
        temp = tempfile.NamedTemporaryFile(dir=directory, delete=False)
        try:
            with temp:
                temp.write(data)
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


class Account:
    """Network work is serialized on the language queue. UI reads immutable snapshots."""

    def __init__(self):
        self._write_lock = Lock()
        try:
            self.profile = load()
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.profile = Profile(uuid4().urn, paused="storage")
        self.message = MESSAGES.get(self.profile.paused, "")

    def commit(self, **changes):
        # Esc can return the UI to idle while a refresh is finishing. Always
        # merge into the latest snapshot, never restore an old sharing preference.
        with self._write_lock:
            profile = replace(self.profile, **changes)
            try:
                save(profile)
            except OSError:
                self.profile = replace(profile, paused="storage")
                self.message = MESSAGES["storage"]
                raise api.PlanError("storage") from None
            self.profile = profile

    def _failed(self, exc):
        code = exc.code
        changes = {}
        if isinstance(exc, auth.AuthError) and code == "expired" and self.profile.session:
            changes["session"] = self.profile.session.without_tokens()
        if code in _PAUSE and code != "storage":
            try:
                self.commit(paused=code, **changes)
            except api.PlanError:
                return
        self.message = MESSAGES.get(code, MESSAGES["unavailable"])

    def _token(self):
        session = self.profile.session
        if not self.profile.enabled:
            raise api.PlanError("denied")
        if session.expires_at <= time.time() + 90:
            new = auth.refresh(session)
            if (new.client_id, new.sub) != (session.client_id, session.sub):
                raise auth.AuthError("invalid")
            self.commit(session=new)
            if not self.profile.enabled:
                raise api.PlanError("denied")
        return self.profile.session.access_token

    def manage(self, action, cancel, open_browser):
        """Network-side account changes. Only an explicit user action opens sign-in."""
        try:
            if action == "disconnect":
                self._disconnect()
                return
            if action == "connect":
                if self.profile.paused == "storage":
                    raise api.PlanError("storage")
                self.commit()  # persist the installation ID before opening a browser
                old = self.profile.session
                session = auth.sign_in(self.profile.host, old, cancel, open_browser)
                if cancel.is_set():
                    raise auth.AuthError("cancelled")
                if old and (session.sub, session.client_id) != (old.sub, old.client_id):
                    raise auth.AuthError("invalid")
                self.commit(session=session, paused="", models=())
            elif action != "retry":
                raise ValueError("unknown account action")
            token = self._token()
            if cancel.is_set():
                raise auth.AuthError("cancelled")
            models = tuple(api.list_models(token))
            if cancel.is_set():
                raise auth.AuthError("cancelled")
            if not models:
                raise api.PlanError("model")
            selected = self.profile.model
            if selected not in dict(models):
                selected = models[0][0]
            self.commit(models=models, model=selected, paused="")
            self.message = "已连接。可分别选择哪些文字交给 ChatGPT 处理。"
        except (api.PlanError, auth.AuthError) as exc:
            self._failed(exc)

    def _disconnect(self):
        session = self.profile.session
        if not session:
            return
        try:
            revoked = auth.revoke(session)
        except Exception:
            revoked = False
        finally:
            try:
                self.commit(session=session.without_tokens(), models=(), model="", paused="")
            except api.PlanError:
                # Never leave a usable persisted session after a failed sign-out write.
                with _directory(account=True) as directory:
                    if directory and _regular(directory / _FILE):
                        (directory / _FILE).unlink()
                raise
        self.message = ("已断开并清除本机登录凭据。" if revoked else
                        "已清除本机登录凭据，未能确认远端撤销。请到 ChatGPT 设置中断开连接。")

    def complete(self, *, assist, instructions, text, timeout, cancel):
        if cancel():
            raise api.PlanError("cancelled")
        if not self.profile.uses(assist):
            raise api.PlanError(self.profile.paused or "denied")
        try:
            token = self._token()
            if cancel() or not self.profile.uses(assist):
                raise api.PlanError("cancelled")
            answer = api.generate(token, self.profile.model, instructions, text,
                                  timeout=timeout, cancel=cancel)
            if cancel():
                raise api.PlanError("cancelled")
            self.message = ""
            return answer
        except (auth.AuthError, api.PlanError) as exc:
            self._failed(exc)
            raise api.PlanError(exc.code) from None

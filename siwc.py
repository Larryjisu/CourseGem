import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from urllib.parse import urlencode

import httpx
import jwt
import win32crypt
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPES = {"resource.invoke", "chatgpt.tokens.use.direct"}


class ChatGPTConnection:
    """One ChatGPT account for this local Windows app installation."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.credentials = data_dir / "chatgpt.dpapi"
        self.lock = threading.RLock()
        self.pending = None
        self.error = None
        self.router = APIRouter()
        self.router.add_api_route("/api/chatgpt", self.status)
        self.router.add_api_route("/api/chatgpt/connect", self.connect, methods=["POST"])
        self.router.add_api_route("/auth/callback", self.callback, include_in_schema=False)

    def _load(self):
        if not self.credentials.exists():
            return {}
        _, text = win32crypt.CryptUnprotectData(self.credentials.read_bytes(), None, None, None, 1)
        return json.loads(text)

    def _save(self, registration):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        blob = win32crypt.CryptProtectData(
            json.dumps(registration).encode(), "HUFS Curator ChatGPT", None, None, None, 1,
        )
        temp = self.credentials.with_suffix(".tmp")
        temp.write_bytes(blob)
        temp.replace(self.credentials)

    def _host_id(self):
        path = self.data_dir / "chatgpt-host-id"
        if not path.exists():
            self.data_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(uuid.uuid4().urn, encoding="ascii")
        return path.read_text(encoding="ascii").strip()

    @staticmethod
    def _request_token(**form):
        try:
            result = httpx.post(
                f"{ISSUER}/api/accounts/oauth/token",
                data={"resource": RESOURCE, **form}, timeout=20,
            )
            result.raise_for_status()
            return result.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise RuntimeError("ChatGPT가 토큰 요청을 승인하지 않았습니다. 다시 연결해 주세요.") from exc

    @staticmethod
    def _token_record(response, previous):
        scopes = response.get("scope", previous.get("scope", ""))
        if not PLAN_SCOPES.issubset(scopes.split()):
            raise RuntimeError("ChatGPT 플랜 사용 권한이 승인되지 않았습니다.")
        if response.get("token_type", "").lower() != "bearer":
            raise RuntimeError("ChatGPT 토큰 유형을 확인하지 못했습니다.")
        return {
            **previous,
            "scope": scopes,
            "access_token": response["access_token"],
            "refresh_token": response.get("refresh_token") or previous["refresh_token"],
            "expires_at": time.time() + int(response["expires_in"]),
        }

    def status(self):
        with self.lock:
            try:
                return {"connected": bool(self._load()), "error": self.error,
                        "pending": bool(self.pending and time.monotonic() <= self.pending[4])}
            except Exception:
                return {"connected": False, "error": "Windows에서 저장된 연결을 열지 못했습니다."}

    def connect(self, request: Request):
        with self.lock:
            if request.url.hostname != "127.0.0.1":
                raise HTTPException(400, "127.0.0.1 주소에서 앱을 열어 주세요.")
            old = self._load()
            state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
            redirect = str(request.base_url).rstrip("/") + "/auth/callback"
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            query = {
                "client_id": old.get("client_id", "dynamic_agent_client"),
                "ext_agent_host_id": self._host_id(),
                "redirect_uri": redirect,
                "response_type": "code",
                "scope": SCOPES,
                "resource": RESOURCE,
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
            if old:
                query["id_token_hint"] = old["id_token"]
            else:
                query["agent_name_hint"] = "HUFS Curator"
            self.pending = (state, nonce, verifier, redirect, time.monotonic() + 600, old)
            self.error = None
        if not webbrowser.open(f"{ISSUER}/api/accounts/authorize?{urlencode(query)}"):
            raise HTTPException(503, "시스템 브라우저를 열지 못했습니다.")
        return {"started": True}

    def callback(self, state: str = "", code: str = "", client_id: str = "", error: str = ""):
        headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        with self.lock:
            pending = self.pending
            if not pending or time.monotonic() > pending[4] or not hmac.compare_digest(state, pending[0]):
                return HTMLResponse("Invalid or expired sign-in. Return to HUFS Curator.", 400, headers)
            self.pending = None
            _, nonce, verifier, redirect, _, old = pending
            try:
                issued_client = old.get("client_id") or client_id
                if error or not code or not issued_client.startswith("oaiapp_") or (
                    old and client_id and client_id != issued_client
                ):
                    raise RuntimeError("ChatGPT 연결이 취소되었거나 등록 응답이 올바르지 않습니다.")
                response = self._request_token(
                    grant_type="authorization_code", code=code, client_id=issued_client,
                    code_verifier=verifier, redirect_uri=redirect,
                )
                discovery = httpx.get(f"{ISSUER}/.well-known/openid-configuration", timeout=15)
                discovery.raise_for_status()
                config = discovery.json()
                if config["issuer"] != ISSUER or not config["jwks_uri"].startswith(f"{ISSUER}/"):
                    raise RuntimeError("ChatGPT 서명 키의 주소를 확인하지 못했습니다.")
                id_token = response["id_token"]
                jwks = jwt.PyJWKClient(config["jwks_uri"], timeout=15)
                claims = jwt.decode(
                    id_token, jwks.get_signing_key_from_jwt(id_token).key,
                    algorithms=["RS256", "ES256"], audience=issued_client, issuer=ISSUER,
                    options={"require": ["sub", "iat", "exp", "nonce"]},
                )
                if claims["nonce"] != nonce or (old and old["subject"] != claims["sub"]):
                    raise RuntimeError("승인된 ChatGPT 계정과 로그인 요청이 일치하지 않습니다.")
                record = self._token_record(response, {**old, "scope": ""})
                self._save({**record, "id_token": id_token, "client_id": issued_client, "subject": claims["sub"]})
            except RuntimeError as exc:
                self.error = str(exc)
                return HTMLResponse("ChatGPT connection failed. Return to HUFS Curator.", 400, headers)
            except Exception:
                self.error = "ChatGPT 인증을 검증하거나 저장하지 못했습니다."
                return HTMLResponse("ChatGPT connection failed. Return to HUFS Curator.", 400, headers)
        return HTMLResponse("HUFS Curator connected. You may close this tab.", headers=headers)

    def access_token(self):
        with self.lock:
            record = self._load()
            if not record:
                return None
            if record["expires_at"] <= time.time() + 120:
                response = self._request_token(
                    grant_type="refresh_token", client_id=record["client_id"],
                    refresh_token=record["refresh_token"],
                )
                record = self._token_record(response, record)
                self._save(record)
            return record["access_token"]

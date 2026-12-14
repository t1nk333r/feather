"""OIDC sign-in ("Sign in with Pocket ID") next to the admin password.

No network: requests.Session.send is replaced by a fake provider that
serves discovery, a JWKS made from a test key pair, and a token endpoint
that checks the PKCE verifier and signs ID tokens with that key.
"""

import base64
import hashlib
import importlib
import json
import logging
import time
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
import requests
from joserfc import jwt
from joserfc.jwk import RSAKey

TEST_ADMIN_PASSWORD = "test-password-not-a-real-secret"
TEST_SECRET_KEY = "test-secret-key"
ISSUER = "https://id.example.test"
CLIENT_ID = "feather-test-client"
CLIENT_SECRET = "test-client-secret-not-real"
BASE_URL = "https://feather.example.test"
CALLBACK = BASE_URL + "/auth/oidc/callback"
OWNER_SUB = "owner-sub-1"


@pytest.fixture(scope="module")
def signing_key():
    return RSAKey.generate_key(2048, parameters={"kid": "k1"})


class FakeProvider:
    """Answers the three provider URLs. Tests tweak the attributes."""

    def __init__(self, key):
        self.key = key
        self.sign_key = key                 # swap for a forged signature
        self.issuer = ISSUER
        self.discovery_overrides = {}
        self.claim_overrides = {}
        self.groups = []
        self.sub = OWNER_SUB
        self.unreachable = False
        self.challenge = None               # code_challenge from the authorize URL
        self.nonce = None
        self.token_requests = []

    def discovery(self):
        doc = {
            "issuer": self.issuer,
            "authorization_endpoint": ISSUER + "/authorize",
            "token_endpoint": ISSUER + "/api/oidc/token",
            "jwks_uri": ISSUER + "/.well-known/jwks.json",
            "id_token_signing_alg_values_supported": ["RS256"],
            "code_challenge_methods_supported": ["plain", "S256"],
        }
        doc.update(self.discovery_overrides)
        return doc

    def id_token(self):
        now = int(time.time())
        claims = {"iss": ISSUER, "sub": self.sub, "aud": CLIENT_ID, "iat": now,
                  "exp": now + 300, "nonce": self.nonce, "groups": self.groups,
                  "email": "owner@example.test"}
        claims.update(self.claim_overrides)
        return jwt.encode({"alg": "RS256", "kid": "k1"}, claims, self.sign_key)

    def token(self, prepared):
        form = {k: v[0] for k, v in parse_qs(prepared.body or "").items()}
        self.token_requests.append({"form": form, "headers": dict(prepared.headers)})
        verifier = form.get("code_verifier", "")
        digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if form.get("code") != "good-code" or digest != self.challenge:
            return 400, {"error": "invalid_grant"}
        return 200, {"access_token": "at", "token_type": "Bearer", "expires_in": 300,
                     "id_token": self.id_token()}

    def send(self, session, prepared, **kwargs):
        if self.unreachable:
            raise requests.ConnectionError("provider down")
        url = prepared.url.split("?")[0]
        if url == ISSUER + "/.well-known/openid-configuration":
            status, body = 200, self.discovery()
        elif url == ISSUER + "/.well-known/jwks.json":
            status, body = 200, {"keys": [self.key.as_dict(private=False)]}
        elif url == ISSUER + "/api/oidc/token" and prepared.method == "POST":
            status, body = self.token(prepared)
        else:
            raise AssertionError(f"unexpected request {prepared.method} {url}")
        resp = requests.Response()
        resp.status_code = status
        resp._content = json.dumps(body).encode()
        resp.headers["Content-Type"] = "application/json"
        resp.url = prepared.url
        resp.request = prepared
        return resp


def _make_client(tmp_path, monkeypatch, **env):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_PASSWORD", TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("SECRET_KEY", TEST_SECRET_KEY)
    for name in ("OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET", "OIDC_REDIRECT_URL",
                 "OIDC_ALLOWED_SUBJECTS", "OIDC_ALLOWED_GROUPS", "OIDC_PROVIDER_NAME",
                 "PUBLIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    import app as app_module
    importlib.reload(app_module)
    app_module.app.config["TESTING"] = True
    return app_module


OIDC_ENV = {"OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": CLIENT_ID, "OIDC_CLIENT_SECRET": CLIENT_SECRET,
            "PUBLIC_BASE_URL": BASE_URL, "OIDC_ALLOWED_SUBJECTS": OWNER_SUB}


@pytest.fixture
def provider(signing_key, monkeypatch):
    fake = FakeProvider(signing_key)
    monkeypatch.setattr(requests.Session, "send",
                        lambda session, prepared, **kwargs: fake.send(session, prepared, **kwargs))
    return fake


@pytest.fixture
def make_oidc_client(tmp_path, monkeypatch, provider):
    """make_oidc_client(**env_overrides) -> Flask test client with OIDC on."""
    clients = []

    def make(**overrides):
        env = {**OIDC_ENV, **overrides}
        env = {k: v for k, v in env.items() if v is not None}
        app_module = _make_client(tmp_path, monkeypatch, **env)
        c = app_module.app.test_client()
        c.app_module = app_module
        clients.append(c)
        return c

    yield make


def start_login(client, provider):
    resp = client.get("/auth/oidc/login")
    assert resp.status_code == 302, resp.data
    location = urlparse(resp.headers["Location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == ISSUER + "/authorize"
    params = {k: v[0] for k, v in parse_qs(location.query).items()}
    provider.challenge = params.get("code_challenge")
    provider.nonce = params.get("nonce")
    return params


def finish_login(client, params, code="good-code", state=None):
    query = urlencode({"code": code, "state": state if state is not None else params["state"]})
    return client.get("/auth/oidc/callback?" + query)


def login_error(client):
    return client.get("/api/auth/options").get_json()["error"]


def authed(client):
    return client.get("/api/session").get_json()["authed"]


def assert_refused(client, resp, fragment):
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/"
    assert not authed(client)
    assert client.get("/api/tokens").status_code == 401
    error = login_error(client)
    assert error and fragment in error, error


# --- off by default ---------------------------------------------------------

def test_oidc_is_off_by_default(tmp_path, monkeypatch):
    app_module = _make_client(tmp_path, monkeypatch)
    assert app_module.OIDC_ENABLED is False
    c = app_module.app.test_client()
    assert c.get("/api/auth/options").get_json() == {"oidc": {"enabled": False}, "error": None}
    assert c.get("/auth/oidc/login").status_code == 404
    assert c.get("/auth/oidc/callback?code=x&state=y").status_code == 404
    # The password login is unchanged.
    assert c.post("/api/login", json={"password": TEST_ADMIN_PASSWORD}).status_code == 200
    assert c.get("/api/session").get_json() == {"authed": True}


def test_oidc_stays_off_without_a_callback_url(tmp_path, monkeypatch):
    """Behind a TLS proxy the request looks like http://, so the callback
    must come from configuration. Without one, OIDC stays off."""
    app_module = _make_client(tmp_path, monkeypatch, OIDC_ISSUER=ISSUER, OIDC_CLIENT_ID=CLIENT_ID,
                              OIDC_ALLOWED_SUBJECTS=OWNER_SUB)
    assert app_module.OIDC_ENABLED is False
    assert app_module.app.test_client().get("/auth/oidc/login").status_code == 404


def test_blank_env_keys_count_as_unset(tmp_path, monkeypatch):
    app_module = _make_client(tmp_path, monkeypatch, OIDC_ISSUER="", OIDC_CLIENT_ID="",
                              OIDC_CLIENT_SECRET="", OIDC_ALLOWED_SUBJECTS="")
    assert app_module.OIDC_ENABLED is False


def test_options_offer_the_button_when_configured(make_oidc_client):
    c = make_oidc_client(OIDC_PROVIDER_NAME="Pocket ID")
    assert c.get("/api/auth/options").get_json() == {
        "oidc": {"enabled": True, "name": "Pocket ID", "url": "/auth/oidc/login"}, "error": None}


def test_admin_page_has_the_hidden_button():
    with open("templates/index.html", encoding="utf-8") as f:
        html = f.read()
    assert '<div id="oidcLoginGroup" hidden>' in html
    assert "/api/auth/options" in html


# --- happy path -------------------------------------------------------------

def test_login_redirect_uses_pkce_state_nonce_and_configured_callback(make_oidc_client, provider):
    c = make_oidc_client()
    params = start_login(c, provider)
    assert params["response_type"] == "code"
    assert params["client_id"] == CLIENT_ID
    assert params["redirect_uri"] == CALLBACK
    assert params["scope"].split() == ["openid", "profile", "email", "groups"]
    assert params["code_challenge_method"] == "S256"
    assert len(params["state"]) >= 20 and len(params["nonce"]) >= 20
    assert len(params["code_challenge"]) == 43


def test_explicit_redirect_url_wins(make_oidc_client, provider):
    c = make_oidc_client(OIDC_REDIRECT_URL="https://other.example.test/auth/oidc/callback")
    assert start_login(c, provider)["redirect_uri"] == "https://other.example.test/auth/oidc/callback"


def test_happy_path_sets_the_password_login_session(make_oidc_client, provider):
    c = make_oidc_client()
    params = start_login(c, provider)
    resp = finish_login(c, params)
    assert resp.status_code == 302 and resp.headers["Location"] == "/"
    assert authed(c)
    assert c.get("/api/tokens").status_code == 200
    assert login_error(c) is None
    with c.session_transaction() as s:
        assert dict(s) == {"authed": True, "pw": c.app_module._password_fingerprint(), "_permanent": True}
    # Confidential client: HTTP Basic, the PKCE verifier, the same callback.
    request = provider.token_requests[-1]
    assert request["form"]["grant_type"] == "authorization_code"
    assert request["form"]["redirect_uri"] == CALLBACK
    expected = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    assert request["headers"]["Authorization"] == "Basic " + expected


def test_same_session_as_password_login(make_oidc_client, provider):
    c = make_oidc_client()
    c.post("/api/login", json={"password": TEST_ADMIN_PASSWORD})
    with c.session_transaction() as s:
        password_session = dict(s)
    c.post("/api/logout")
    finish_login(c, start_login(c, provider))
    with c.session_transaction() as s:
        assert dict(s) == password_session


def test_public_client_sends_no_secret(make_oidc_client, provider):
    c = make_oidc_client(OIDC_CLIENT_SECRET=None)
    finish_login(c, start_login(c, provider))
    assert authed(c)
    request = provider.token_requests[-1]
    assert "Authorization" not in request["headers"]
    assert request["form"]["client_id"] == CLIENT_ID
    assert "client_secret" not in request["form"]


def test_password_change_signs_out_an_oidc_session(make_oidc_client, provider):
    c = make_oidc_client()
    finish_login(c, start_login(c, provider))
    assert authed(c)
    c.app_module.ADMIN_PASSWORD = "a-new-password"
    assert not authed(c)


def test_group_allow_list(make_oidc_client, provider):
    c = make_oidc_client(OIDC_ALLOWED_SUBJECTS=None, OIDC_ALLOWED_GROUPS="admins")
    provider.sub = "someone-else"
    provider.groups = ["users", "admins"]
    finish_login(c, start_login(c, provider))
    assert authed(c)


# --- access control ---------------------------------------------------------

def test_subject_not_on_allow_list_is_denied(make_oidc_client, provider):
    c = make_oidc_client()
    provider.sub = "a-stranger"
    resp = finish_login(c, start_login(c, provider))
    assert_refused(c, resp, "may not sign in")
    assert login_error(c) is None           # shown once


def test_group_not_on_allow_list_is_denied(make_oidc_client, provider):
    c = make_oidc_client(OIDC_ALLOWED_SUBJECTS=None, OIDC_ALLOWED_GROUPS="admins")
    provider.sub = "a-stranger"
    provider.groups = ["users"]
    assert_refused(c, finish_login(c, start_login(c, provider)), "may not sign in")


def test_groups_claim_of_the_wrong_type_is_denied(make_oidc_client, provider):
    c = make_oidc_client(OIDC_ALLOWED_SUBJECTS=None, OIDC_ALLOWED_GROUPS="admins")
    provider.sub = "a-stranger"
    provider.groups = {"admins": True}
    assert_refused(c, finish_login(c, start_login(c, provider)), "may not sign in")


def test_empty_allow_list_fails_closed(make_oidc_client, provider):
    c = make_oidc_client(OIDC_ALLOWED_SUBJECTS=None)
    # The button still shows, so the operator sees why it refuses.
    assert c.get("/api/auth/options").get_json()["oidc"]["enabled"] is True
    resp = c.get("/auth/oidc/login")
    assert resp.status_code == 302 and resp.headers["Location"] == "/"
    assert provider.challenge is None       # never sent to the provider
    error = login_error(c)
    assert "OIDC_ALLOWED_SUBJECTS" in error and "OIDC_ALLOWED_GROUPS" in error


def test_allow_list_emptied_mid_flow_fails_closed(make_oidc_client, provider):
    c = make_oidc_client()
    params = start_login(c, provider)
    c.app_module.OIDC_ALLOWED_SUBJECTS = set()
    assert_refused(c, finish_login(c, params), "OIDC_ALLOWED_SUBJECTS")
    assert provider.token_requests == []


# --- protocol failures ------------------------------------------------------

def test_state_mismatch_is_refused(make_oidc_client, provider):
    c = make_oidc_client()
    params = start_login(c, provider)
    assert_refused(c, finish_login(c, params, state="forged-state"), "expired or was already used")
    assert provider.token_requests == []


def test_state_cannot_be_replayed(make_oidc_client, provider):
    c = make_oidc_client()
    params = start_login(c, provider)
    finish_login(c, params)
    c.post("/api/logout")
    assert_refused(c, finish_login(c, params), "expired or was already used")


def test_callback_from_another_browser_is_refused(make_oidc_client, provider):
    c = make_oidc_client()
    params = start_login(c, provider)
    other = c.app_module.app.test_client()
    assert_refused(other, finish_login(other, params), "expired or was already used")


def test_nonce_mismatch_is_refused(make_oidc_client, provider):
    c = make_oidc_client()
    params = start_login(c, provider)
    provider.nonce = "some-other-nonce"
    assert_refused(c, finish_login(c, params), "failed verification")


def test_missing_nonce_is_refused(make_oidc_client, provider):
    c = make_oidc_client()
    params = start_login(c, provider)
    provider.nonce = None
    provider.claim_overrides = {"nonce": None}
    assert_refused(c, finish_login(c, params), "failed verification")


def test_bad_signature_is_refused(make_oidc_client, provider):
    c = make_oidc_client()
    params = start_login(c, provider)
    provider.sign_key = RSAKey.generate_key(2048, parameters={"kid": "k1"})
    assert_refused(c, finish_login(c, params), "failed verification")


def test_hmac_algorithms_are_refused(make_oidc_client, provider):
    """Even if discovery lists only HS256, an ID token must carry the
    provider's asymmetric signature, so sign-in is refused up front."""
    c = make_oidc_client()
    provider.discovery_overrides = {"id_token_signing_alg_values_supported": ["HS256"]}
    resp = c.get("/auth/oidc/login")
    assert resp.headers["Location"] == "/"
    assert "no ID token algorithm" in login_error(c)


@pytest.mark.parametrize("claims, why", [
    ({"aud": "another-client"}, "audience"),
    ({"aud": ["another-client"]}, "audience list"),
    # azp alone is not enough: Authlib checks aud only when told to.
    ({"aud": "another-client", "azp": CLIENT_ID}, "audience with our azp"),
    ({"iss": "https://evil.example.test"}, "issuer"),
    ({"exp": int(time.time()) - 3600, "iat": int(time.time()) - 4000}, "expired"),
    ({"sub": None}, "no subject"),
])
def test_bad_claims_are_refused(make_oidc_client, provider, claims, why):
    c = make_oidc_client()
    params = start_login(c, provider)
    provider.claim_overrides = claims
    assert_refused(c, finish_login(c, params), "failed verification")


def test_wrong_code_is_refused(make_oidc_client, provider):
    c = make_oidc_client()
    params = start_login(c, provider)
    assert_refused(c, finish_login(c, params, code="bad-code"), "did not complete")


def test_provider_denial_is_shown(make_oidc_client, provider):
    c = make_oidc_client()
    params = start_login(c, provider)
    query = urlencode({"error": "access_denied", "error_description": "<b>crafted</b>", "state": params["state"]})
    resp = c.get("/auth/oidc/callback?" + query)
    assert_refused(c, resp, "canceled or denied")


def test_unreachable_provider_is_an_error_not_a_500(make_oidc_client, provider):
    c = make_oidc_client()
    provider.unreachable = True
    resp = c.get("/auth/oidc/login")
    assert_refused(c, resp, "Could not reach Pocket ID")


def test_provider_down_at_callback_is_an_error_not_a_500(make_oidc_client, provider):
    c = make_oidc_client()
    params = start_login(c, provider)
    provider.unreachable = True
    assert_refused(c, finish_login(c, params), "Could not reach")


def test_discovery_issuer_must_match(make_oidc_client, provider):
    c = make_oidc_client()
    provider.discovery_overrides = {"issuer": "https://evil.example.test"}
    assert_refused(c, c.get("/auth/oidc/login"), "issuer does not match")


def test_discovery_without_s256_is_refused(make_oidc_client, provider):
    c = make_oidc_client()
    provider.discovery_overrides = {"code_challenge_methods_supported": ["plain"]}
    assert_refused(c, c.get("/auth/oidc/login"), "PKCE")


def test_secrets_and_tokens_never_reach_the_log(make_oidc_client, provider, caplog):
    caplog.set_level(logging.DEBUG)
    c = make_oidc_client()
    finish_login(c, start_login(c, provider))
    c.post("/api/logout")
    params = start_login(c, provider)
    provider.sign_key = RSAKey.generate_key(2048, parameters={"kid": "k1"})
    finish_login(c, params)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert CLIENT_SECRET not in text
    assert provider.id_token().split(".")[1] not in text


# --- invariants -------------------------------------------------------------

def test_public_routes_stay_unauthenticated_with_oidc_on(make_oidc_client, provider):
    c = make_oidc_client()
    for path in ("/source.json", "/qr", "/store", "/api/apps", "/api/version", "/api/auth/options"):
        assert c.get(path).status_code == 200, path
    assert c.get("/api/tokens").status_code == 401
    assert c.post("/api/delete-app", json={"bundleIdentifier": "x"}).status_code == 401


def test_api_tokens_still_cannot_reach_admin_routes(make_oidc_client, provider):
    c = make_oidc_client()
    c.post("/api/login", json={"password": TEST_ADMIN_PASSWORD})
    token = c.post("/api/tokens", json={"name": "ci"}).get_json()["token"]
    c.post("/api/logout")
    headers = {"Authorization": f"Bearer {token}"}
    assert c.get("/api/apps", headers=headers).status_code == 200
    assert c.get("/api/tokens", headers=headers).status_code == 401

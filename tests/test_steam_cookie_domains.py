import html
import json
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

import config
from app import gift_engine
from app.routes import auth, gift
from steam.session import parse_cookies
import utils.proxy_manager as proxy_manager


COMMUNITY = config.STEAM_COMMUNITY_HOST
STORE = config.STEAM_STORE_HOST
CHECKOUT = config.STEAM_CHECKOUT_HOST
STEAM_ID = "76561198000000000"


def cookie(host, steam_id=STEAM_ID):
    return f"sessionid={host}; steamLoginSecure={steam_id}%7C%7C{host}"


@pytest.fixture
def browser(monkeypatch):
    account = {"id": "current", "steam_id": STEAM_ID}
    current = dict(account)
    save = Mock()
    verify = Mock(return_value=True)
    monkeypatch.setattr(auth, "get_current_account", lambda: current)
    monkeypatch.setattr(auth, "update_steam_creds", save)
    monkeypatch.setattr(auth, "_verify_steam_cookies_valid", verify)
    monkeypatch.setattr(auth, "fetch_steam_profile_via_api", lambda *_args: ("", ""))
    monkeypatch.setattr(auth, "update_account", Mock())
    entries = [
        {"domain": host, "name": name, "value": value}
        for host in (COMMUNITY, STORE, CHECKOUT)
        for name, value in parse_cookies(cookie(host)).items()
    ]
    requested_hosts = []

    def read(urls):
        host = urlsplit(urls[0]).hostname
        requested_hosts.append(host)
        return [entry for entry in entries if entry["domain"] == host]

    return SimpleNamespace(
        account=account, current=current, save=save, verify=verify, entries=entries,
        page=SimpleNamespace(goto=Mock(return_value=SimpleNamespace(status=200))),
        context=SimpleNamespace(cookies=read), requested_hosts=requested_hosts,
    )


def test_browser_uses_distinct_store_checkout_and_community_cookies(browser):
    result = auth._finish_steam_browser_login(browser.page, browser.context, browser.account)

    assert result["ok"] is True
    assert browser.requested_hosts == [COMMUNITY, STORE, CHECKOUT]
    browser.verify.assert_called_once_with(cookie(COMMUNITY), STEAM_ID)
    browser.save.assert_called_once_with(
        cookie(COMMUNITY), COMMUNITY, STEAM_ID,
        cookies_by_host={STORE: cookie(STORE), CHECKOUT: cookie(CHECKOUT)},
    )


@pytest.mark.parametrize("failure", ["missing_community", "account_changed", "rejected", "network"])
def test_browser_does_not_overwrite_existing_credentials_when_validation_fails(browser, failure):
    if failure == "missing_community":
        browser.entries[:] = [entry for entry in browser.entries if entry["domain"] != COMMUNITY]
    elif failure == "account_changed":
        browser.current["id"] = "another"
    else:
        browser.verify.return_value = None if failure == "network" else False
    result = auth._finish_steam_browser_login(browser.page, browser.context, browser.account)
    assert result["ok"] is False
    assert result["error"]
    browser.save.assert_not_called()


def test_manual_cookie_rejects_wrong_account_and_mismatched_session(browser):
    wrong_account = auth.ManualCookieBody(cookies=cookie(COMMUNITY, "123"))
    wrong_session = auth.ManualCookieBody(cookies=cookie(COMMUNITY), session_id="wrong")
    assert auth.api_auth_manual_cookie("steam", wrong_account)["ok"] is False
    assert auth.api_auth_manual_cookie("steam", wrong_session)["ok"] is False
    browser.save.assert_not_called()
    browser.verify.assert_not_called()


def test_manual_cookie_keeps_scoped_credentials_for_same_account(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "_CREDENTIALS_FILE", tmp_path / "credentials.json")
    monkeypatch.setattr(config, "_cache", {})
    config.save_credentials({"steam": {"cookies": cookie(COMMUNITY), "steam_id": STEAM_ID}})
    assert config.steam_cookie_for_host(config.get_steam(), STORE) == cookie(COMMUNITY)
    config.update_steam_credentials(
        cookie(COMMUNITY), COMMUNITY, STEAM_ID,
        cookies_by_host={STORE: cookie(STORE), CHECKOUT: cookie(CHECKOUT)},
    )
    config.update_steam_credentials(cookie("updated"), "updated", STEAM_ID)
    steam = config.get_steam()
    assert config.steam_cookie_for_host(steam, COMMUNITY) == cookie("updated")
    assert config.steam_cookie_for_host(steam, STORE) == cookie(STORE)
    assert config.steam_cookie_for_host(steam, CHECKOUT) == cookie(CHECKOUT)
    config.update_steam_credentials(cookie("updated", "123"), "updated", "123")
    assert config.steam_cookie_for_host(config.get_steam(), CHECKOUT) == ""


@pytest.mark.parametrize(
    ("currency_id", "amount", "country", "expected"),
    [(23, "0", "CN", (0, "CNY", "CN")), (8, "12300", "JP", (123, "JPY", "JP"))],
)
def test_wallet_fallback_uses_store_cookie_and_preserves_balance(
    monkeypatch, currency_id, amount, country, expected,
):
    monkeypatch.setattr(proxy_manager, "get_proxy_manager", lambda: SimpleNamespace(get_proxies_for_request=lambda: None))
    calls = []
    store_page = html.escape(json.dumps({"webapi_token": "test-token", "country_code": "CN"}), quote=True)

    def read(url, **kwargs):
        target = urlsplit(url)
        host = target.hostname
        calls.append(host)
        if host == COMMUNITY:
            assert kwargs["cookies"].get("sessionid", domain=COMMUNITY) == COMMUNITY
            return SimpleNamespace(status_code=200, url=url, text="")
        assert host == STORE and target.path == "/account/"
        assert kwargs["cookies"].get("sessionid", domain=STORE) == STORE
        return SimpleNamespace(status_code=200, url=url, text=f'<div data-store_user_config="{store_page}"></div>')

    def read_wallet(url, **kwargs):
        target = urlsplit(url)
        assert target.hostname == "api.steampowered.com"
        assert target.path == "/IUserAccountService/GetClientWalletDetails/v1/"
        calls.append(target.hostname)
        assert "cookies" not in kwargs
        assert kwargs["data"]["access_token"] == "test-token"
        assert kwargs["allow_redirects"] is False
        return SimpleNamespace(
            status_code=200, url=url,
            json=lambda: {"response": {
                "has_wallet": True, "balance": amount, "currency_code": currency_id,
                "wallet_country_code": country, "user_country_code": "US",
            }},
        )

    monkeypatch.setattr(gift_engine.requests, "get", read)
    monkeypatch.setattr(gift_engine.requests, "post", read_wallet)
    wallet = gift_engine.get_wallet_balance(cookie(COMMUNITY), store_cookies_raw=cookie(STORE))
    assert (wallet["balance_raw"], wallet["currency_code"], wallet["country_code"]) == expected
    assert calls == [COMMUNITY, STORE, "api.steampowered.com"]


@pytest.mark.parametrize("status,path,message", [(403, "/market/", "HTTP 403"), (200, "/login/", "要求登录")])
def test_wallet_reports_failing_stage_and_never_uses_community_cookie_for_missing_store(
    monkeypatch, status, path, message,
):
    monkeypatch.setattr(proxy_manager, "get_proxy_manager", lambda: SimpleNamespace(get_proxies_for_request=lambda: None))
    read = Mock(return_value=SimpleNamespace(status_code=status, url=f"https://{COMMUNITY}{path}", text=""))
    monkeypatch.setattr(gift_engine.requests, "get", read)
    with pytest.raises(RuntimeError, match=message):
        gift_engine.get_wallet_balance(cookie(COMMUNITY), store_cookies_raw="")
    assert read.call_count == 1


def test_scoped_gift_request_requires_store_and_checkout_before_starting(monkeypatch):
    monkeypatch.setattr(gift, "get_current_account", lambda: {"steam_id": STEAM_ID})
    monkeypatch.setattr(gift, "get_steam_credentials", lambda: {
        "steam_id": STEAM_ID, "cookies": cookie(COMMUNITY), "cookies_by_host": {STORE: cookie(STORE)},
    })
    launch = Mock()
    monkeypatch.setattr(gift, "_new_task", launch)
    assert gift.api_gift_send(gift.GiftBody(friend_steamid=STEAM_ID, item_id="1", item_type="subid"))["ok"] is False
    launch.assert_not_called()

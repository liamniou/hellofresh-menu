"""HelloFresh SE API client.

Login goes through a real browser (Camoufox) because /gw/login sits behind a
Cloudflare managed challenge. Every other /gw/ endpoint works with plain HTTP
and a bearer token.
"""
import asyncio
import logging
import re
import time

import requests

log = logging.getLogger("hf")

BASE = "https://www.hellofresh.se"
COUNTRY = "SE"
LOCALE = "sv-SE"
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:135.0) Gecko/20100101 Firefox/135.0"


class HelloFresh:
    def __init__(self, username=None, password=None):
        self.username = username
        self.password = password
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept": "application/json"})
        self.user_token = None
        self.anon_token = None

    # ---------- auth ----------
    def login(self):
        if not (self.username and self.password):
            raise RuntimeError("HF_USERNAME/HF_PASSWORD not set")
        self.user_token = asyncio.run(self._browser_login())
        log.info("logged in to HelloFresh")

    async def _browser_login(self):
        from camoufox.async_api import AsyncCamoufox

        async with AsyncCamoufox(headless=True, geoip=True, humanize=True, locale=LOCALE) as browser:
            page = await browser.new_page()
            await page.goto(f"{BASE}/login", wait_until="domcontentloaded", timeout=120_000)
            await page.wait_for_selector("input[name=username]", timeout=90_000)
            await page.wait_for_timeout(3000)
            # Usercentrics cookie banner overlays the form and swallows clicks.
            for sel in ("[data-testid=uc-accept-all-button]", "#usercentrics-root >> text=Acceptera",
                        "button:has-text('Acceptera')", "button:has-text('Godkänn')"):
                try:
                    await page.click(sel, timeout=3000)
                    break
                except Exception:
                    pass
            await page.fill("input[name=username]", self.username)
            await page.fill("input[name=password]", self.password)
            await page.wait_for_timeout(700)
            async with page.expect_response(
                lambda r: "/gw/login" in r.url and r.request.method == "POST", timeout=90_000
            ) as resp_info:
                await page.press("input[name=password]", "Enter")
            resp = await resp_info.value
            if resp.status != 200:
                raise RuntimeError(f"login failed: HTTP {resp.status}")
            data = await resp.json()
            return data["access_token"]

    def get_anon_token(self):
        if self.anon_token:
            return self.anon_token
        r = self.s.get(f"{BASE}/menus", headers={"Accept": "text/html"}, timeout=60)
        r.raise_for_status()
        m = re.search(r'"serverAuth"\s*:\s*\{[^}]*?"access_token"\s*:\s*"([^"]+)"', r.text)
        if not m:
            raise RuntimeError("anonymous token not found on /menus page")
        self.anon_token = m.group(1)
        return self.anon_token

    def _get(self, path, params=None, token=None, retries=3):
        token = token or self.user_token or self.get_anon_token()
        for attempt in range(retries):
            r = None
            try:
                r = self.s.get(f"{BASE}/gw/{path}", params=params, timeout=60,
                               headers={"Authorization": f"Bearer {token}"})
                r.raise_for_status()
                return r.json()
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError):
                retryable = r is None or r.status_code == 429 or r.status_code >= 500
                if attempt == retries - 1 or not retryable:
                    raise
                time.sleep(3 * (attempt + 1))

    # ---------- subscription / personalised menu ----------
    def subscription(self, subscription_id=None):
        items = self._get("api/customers/me/subscriptions", {"country": COUNTRY})["items"]
        if subscription_id:
            items = [s for s in items if str(s["id"]) == str(subscription_id)] or items
        active = [s for s in items if s.get("isActive")] or items
        if not active:
            raise RuntimeError("no subscriptions on this account")
        return active[0]

    def delivery_date(self, sub_id, week):
        try:
            return self._get(f"api/subscriptions/{sub_id}/delivery_dates/{week}",
                             {"country": COUNTRY, "locale": LOCALE})
        except Exception as e:  # informational only
            log.warning("delivery date for %s: %s", week, e)
            return None

    def my_menu(self, sub, week, sku=None, servings=None, delivery_option=None):
        # The selection is stored per product SKU; querying with a different SKU than the
        # week's actual box (e.g. a one-off 3-meal box) returns HelloFresh's default picks.
        params = {
            "customerPlanId": sub["customerPlanId"],
            "delivery-option": delivery_option or sub["deliveryOption"]["handle"],
            "exclude-feedback": "true",
            "include-filters": "true",
            "include-future-feedback": "false",
            "locale": LOCALE,
            "postcode": sub["shippingAddress"]["postcode"],
            "preference": sub.get("preset") or "",
            "product-sku": sku or sub["product"]["sku"],
            "servings": servings or sub["productType"]["specs"]["size"],
            "subscription": sub["id"],
            "week": week,
        }
        return self._get("my-deliveries/menu", params)

    # ---------- recipe details (public endpoint) ----------
    def recipe(self, recipe_id):
        return self._get(f"recipes/recipes/{recipe_id}",
                         {"country": COUNTRY, "locale": LOCALE},
                         token=self.get_anon_token())


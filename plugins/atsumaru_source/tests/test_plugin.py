"""Atsumaru behind a Cloudflare challenge."""

from __future__ import annotations

import httpx
import respx
from helpers import make_plugin

CF_CHALLENGE = "<html><head><title>Just a moment...</title></head><body>cf_chl_opt</body></html>"


@respx.mock
async def test_atsumaru_solves_a_cloudflare_challenge_for_its_json_api():

    from panel_atsumaru import SITE, AtsumaruSource

    plugin = await make_plugin(AtsumaruSource, flaresolverr_url="http://solver:8191", use_flaresolverr=True)
    respx.get(url__startswith=SITE + "/api/home2/").mock(return_value=httpx.Response(403, text=CF_CHALLENGE))
    solver = respx.post("http://solver:8191/v1").mock(
        return_value=httpx.Response(200, json={"status": "ok", "solution": {"response": '<html><body><pre>{"items": []}</pre></body></html>', "cookies": []}})
    )
    assert (await plugin.browse()).entries == []
    assert solver.call_count == 1

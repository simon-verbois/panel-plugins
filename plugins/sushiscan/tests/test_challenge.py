"""SushiScan behind a Cloudflare challenge."""

from __future__ import annotations

import httpx
import pytest
import respx
from helpers import make_plugin
from panel.sdk import PluginError

CF_CHALLENGE = "<html><head><title>Just a moment...</title></head><body>cf_chl_opt</body></html>"


@respx.mock
async def test_sushiscan_solves_a_cloudflare_challenge_and_reuses_clearance():

    from panel_sushiscan import CATALOGUE, SushiScanSource

    plugin = await make_plugin(SushiScanSource, use_flaresolverr=True, flaresolverr_url="http://solver:8191")
    page = '<div class="listupd"><article class="bs"><div class="bsx"><a href="/catalogue/sample-series/" title="Sample"></a></div></article></div>'
    target = respx.get(CATALOGUE).mock(side_effect=[httpx.Response(403, text=CF_CHALLENGE), httpx.Response(200, text=page)])
    solver = respx.post("http://solver:8191/v1").mock(
        return_value=httpx.Response(200, json={"status": "ok", "solution": {"response": page, "userAgent": "UA/1", "cookies": [{"name": "cf_clearance", "value": "abc"}]}})
    )
    assert [e.remote_id for e in (await plugin.browse()).entries] == ["sample-series"]
    assert solver.call_count == 1
    assert [e.remote_id for e in (await plugin.browse()).entries] == ["sample-series"]
    assert solver.call_count == 1
    assert target.calls[1].request.headers["Cookie"] == "cf_clearance=abc"


@respx.mock
async def test_sushiscan_without_solver_reports_the_refusal():

    from panel_sushiscan import CATALOGUE, SushiScanSource

    plugin = await make_plugin(SushiScanSource)
    respx.get(CATALOGUE).mock(return_value=httpx.Response(403, text=CF_CHALLENGE))
    with pytest.raises(PluginError, match="403"):
        await plugin.browse()

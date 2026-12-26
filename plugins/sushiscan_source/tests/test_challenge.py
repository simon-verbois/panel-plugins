"""Catalogue refusals are reported without retrying outside Chrome."""

from __future__ import annotations

import pytest
import respx
from helpers import make_plugin
from panel.sdk.web import ChallengeError


@respx.mock
async def test_sushiscan_reports_the_browser_refusal():
    from panel_sushiscan import CATALOGUE, SushiScanSource

    plugin = await make_plugin(SushiScanSource)
    request = respx.get(CATALOGUE).respond(403, text="<title>Just a moment...</title>")
    with pytest.raises(ChallengeError):
        await plugin.browse()
    assert request.call_count == 1

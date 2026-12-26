"""Atsumaru catalogue requests use Chrome responses."""

from __future__ import annotations

import pytest
import respx
from helpers import make_plugin
from panel.sdk import PluginError


@respx.mock
async def test_atsumaru_reports_a_catalogue_refusal():
    from panel_atsumaru import SITE, AtsumaruSource

    plugin = await make_plugin(AtsumaruSource)
    request = respx.get(url__startswith=SITE + "/api/home2/").respond(403, text="<title>Just a moment...</title>")
    with pytest.raises(PluginError, match="public catalogue"):
        await plugin.browse()
    assert request.call_count == 1

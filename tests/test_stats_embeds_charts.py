"""Timezone fallbacks and QuickChart URL building in utils/stats_embeds.py."""
import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from utils import stats_embeds as se


def _frozen(at: datetime.datetime):
    """A stand-in for the datetime module whose datetime.now() returns *at*."""
    class Frozen(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return at
    return SimpleNamespace(datetime=Frozen, date=datetime.date, timedelta=datetime.timedelta,
                           timezone=datetime.timezone)


class EasternFallbackTests(unittest.TestCase):
    def test_et_offset_summer_and_winter(self):
        utc = datetime.timezone.utc
        with patch("utils.stats_embeds.datetime", _frozen(datetime.datetime(2026, 7, 1, tzinfo=utc))):
            self.assertEqual(se.et_offset(), (-4, "EDT"))
        with patch("utils.stats_embeds.datetime", _frozen(datetime.datetime(2026, 1, 15, tzinfo=utc))):
            self.assertEqual(se.et_offset(), (-5, "EST"))

    def test_utc_hour_to_et_without_tzdata(self):
        with patch("utils.stats_embeds.EASTERN", None), \
                patch("utils.stats_embeds.et_offset", return_value=(-5, "EST")):
            self.assertEqual(se.utc_hour_to_et(3), "22:00 EST")

    def test_utc_hour_to_et_with_tzdata(self):
        if se.EASTERN is None:
            self.skipTest("tzdata not installed")
        self.assertRegex(se.utc_hour_to_et(12), r"^0[78]:00 E[DS]T$")


class _Resp:
    def __init__(self, status, payload=None):
        self.status = status
        self._payload = payload or {}

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _session(resp=None, error=None):
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    if error:
        session.post.side_effect = error
    else:
        session.post.return_value = resp
    return session


class ChartUrlTests(unittest.IsolatedAsyncioTestCase):
    BIG = {"type": "bar", "data": {"labels": [f"label-{i}" for i in range(400)]}}

    async def test_short_config_is_encoded_inline(self):
        url = await se.chart_url({"type": "bar"})
        self.assertTrue(url.startswith("https://quickchart.io/chart?c="))
        self.assertIn("%7B%22type%22%3A%22bar%22%7D", url)

    async def test_long_config_is_shortened(self):
        with patch("utils.stats_embeds.aiohttp.ClientSession",
                   return_value=_session(_Resp(200, {"url": "https://quickchart.io/chart/render/abc"}))):
            self.assertEqual(await se.chart_url(self.BIG), "https://quickchart.io/chart/render/abc")

    async def test_long_config_falls_back_to_inline_url(self):
        with patch("utils.stats_embeds.aiohttp.ClientSession", return_value=_session(_Resp(500))):
            self.assertTrue((await se.chart_url(self.BIG)).startswith("https://quickchart.io/chart?c="))
        with patch("utils.stats_embeds.aiohttp.ClientSession", return_value=_session(error=OSError("dns"))), \
                self.assertLogs("utils.stats_embeds", level="WARNING"):
            self.assertTrue((await se.chart_url(self.BIG)).startswith("https://quickchart.io/chart?c="))


if __name__ == "__main__":
    unittest.main()

import asyncio
from unittest.mock import AsyncMock, MagicMock

from ingestion.indodax_client import IndodaxClient


def _mock_resp(status=200, json_data=None, text_data=""):
    resp = AsyncMock()
    resp.status = status
    resp.json = AsyncMock(return_value=json_data)
    resp.text = AsyncMock(return_value=text_data)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def test_snap_price_and_qty_sub_1_idr():
    assert IndodaxClient.snap_price(0.4529, 0.001, round_down=True) == 0.452
    assert IndodaxClient.snap_price(0.4521, 0.001, round_down=False) == 0.453
    assert IndodaxClient.snap_price(1420000500, 1000, round_down=True) == 1420000000.0
    assert IndodaxClient.snap_qty(12.9999, 1.0) == 12.0
    assert IndodaxClient.snap_qty(0.000123456, 1e-8) == 0.00012345
    assert IndodaxClient._fmt_price(0.452, 0.001) == "0.452"
    assert IndodaxClient._fmt_price(1420000000.0, 1000.0) == "1420000000"


def test_get_detailed_balance_and_order_status_v2():
    async def _run():
        client = IndodaxClient(api_key="k", api_secret="s")
        sess = MagicMock()
        sess.closed = False
        sess.get = MagicMock(
            side_effect=[
                _mock_resp(200, json_data={"balances": [{"asset": "IDR", "free": "100000", "locked": "50000"}]}),
                _mock_resp(200, text_data='{"orderId": "123", "status": "FILLED", "price": "30000000"}'),
            ]
        )
        client._session = sess

        bal = await client.get_detailed_balance()
        assert bal["idr"]["free"] == 100000.0
        assert bal["idr"]["locked"] == 50000.0
        assert bal["idr"]["total"] == 150000.0

        st = await client.get_order_status("ETH_IDR", "123")
        assert st["status"] == "FILLED"
        # Verify X-APIKEY header and PRIVATE_V2_BASE_URL
        first_call = sess.get.call_args_list[0]
        assert first_call.args[0].startswith("https://api.indodax.com/api/v2/account?")
        assert "X-APIKEY" in first_call.kwargs["headers"]

    asyncio.run(_run())


def test_get_pair_rules_merges_price_increments():
    async def _run():
        client = IndodaxClient()
        sess = MagicMock()
        sess.closed = False
        sess.get = MagicMock(
            side_effect=[
                _mock_resp(200, json_data={"increments": {"btc_idr": "1000", "anime_idr": "0.001"}}),
                _mock_resp(
                    200,
                    json_data=[
                        {
                            "id": "btcidr",
                            "ticker_id": "btc_idr",
                            "base_currency": "idr",
                            "traded_currency_unit": "BTC",
                            "price_precision": "1000",
                            "quantity_increment": "1e-08",
                            "trade_min_base_currency": 10000,
                            "is_maintenance": 0,
                            "is_market_suspended": 0,
                        },
                        {
                            "id": "animeidr",
                            "ticker_id": "anime_idr",
                            "base_currency": "idr",
                            "traded_currency_unit": "ANIME",
                            "price_precision": "0.001",
                            "quantity_increment": "1",
                            "trade_min_base_currency": 10000,
                            "is_maintenance": 0,
                            "is_market_suspended": 0,
                        },
                    ],
                ),
            ]
        )
        client._session = sess
        rules = await client.get_pair_rules()
        assert rules["BTC_IDR"]["price_precision"] == 1000.0
        assert rules["ANIME_IDR"]["price_precision"] == 0.001
        assert rules["ANIME_IDR"]["quantity_increment"] == 1.0

    asyncio.run(_run())

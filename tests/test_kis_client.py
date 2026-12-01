"""Token caching/locking for KisClient._get_token(). No live KIS calls -
the HTTP POST is faked via a stub on client._session.post.
"""
import time

import pytest

from quant.kis_client import KisApiError, KisClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("KIS_TESTACC_APP_KEY", "key")
    monkeypatch.setenv("KIS_TESTACC_APP_SECRET", "secret")
    monkeypatch.setenv("KIS_TESTACC_CANO", "12345678")
    monkeypatch.setenv("KIS_TESTACC_ACNT_PRDT_CD", "01")
    monkeypatch.setattr("quant.kis_client.TOKEN_DIR", tmp_path)
    return KisClient("testacc")


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class TestTokenFileRoundTrip:
    def test_missing_file_returns_none(self, client):
        assert client._read_token_file() is None

    def test_write_then_read(self, client):
        client._token = "abc123"
        client._expires_at = time.time() + 3600
        client._write_token_file()

        assert client._read_token_file() == ("abc123", client._expires_at)

    def test_expired_token_returns_none(self, client):
        client._token = "abc123"
        client._expires_at = time.time() - 10
        client._write_token_file()

        assert client._read_token_file() is None

    def test_malformed_json_returns_none(self, client):
        client._token_path().parent.mkdir(parents=True, exist_ok=True)
        client._token_path().write_text("not json")

        assert client._read_token_file() is None

    def test_written_file_is_owner_only(self, client):
        client._token = "abc123"
        client._expires_at = time.time() + 3600
        client._write_token_file()

        mode = client._token_path().stat().st_mode & 0o777
        assert mode == 0o600


class TestGetTokenCaching:
    def test_reuses_in_memory_token_without_file_or_request(self, client, monkeypatch):
        client._token = "in-memory-token"
        client._expires_at = time.time() + 3600
        monkeypatch.setattr(client, "_read_token_file",
                             lambda: pytest.fail("should not touch the file cache"))

        assert client._get_token() == "in-memory-token"

    def test_reuses_valid_file_cache_without_new_request(self, client, monkeypatch):
        client._token = "cached-token"
        client._expires_at = time.time() + 3600
        client._write_token_file()
        client._token = None  # simulate a fresh process: in-memory cache empty
        client._expires_at = 0.0

        monkeypatch.setattr(
            client, "_request_new_token",
            lambda: pytest.fail("should not request a new token"))

        assert client._get_token() == "cached-token"

    def test_issues_new_token_when_no_cache_exists(self, client, monkeypatch):
        monkeypatch.setattr(client, "_request_new_token", lambda: "brand-new-token")

        assert client._get_token() == "brand-new-token"

    def test_double_checked_lock_reuses_token_written_while_waiting(self, client, monkeypatch):
        """Simulates a second process refreshing the token file in the
        window between our first (unlocked) check and acquiring the lock -
        the whole point of the file lock is that we must pick up that
        token instead of also issuing a new one."""
        original_read = client._read_token_file
        call_count = {"n": 0}

        def read_with_concurrent_write():
            call_count["n"] += 1
            if call_count["n"] == 2:
                client._token = "written-by-other-process"
                client._expires_at = time.time() + 3600
                client._write_token_file()
            return original_read()

        monkeypatch.setattr(client, "_read_token_file", read_with_concurrent_write)
        monkeypatch.setattr(
            client, "_request_new_token",
            lambda: pytest.fail("should not issue a new token"))

        assert client._get_token() == "written-by-other-process"


class TestInvalidateToken:
    def test_clears_memory_and_deletes_file(self, client):
        client._token = "abc123"
        client._expires_at = time.time() + 3600
        client._write_token_file()

        client._invalidate_token()

        assert client._token is None
        assert client._expires_at == 0.0
        assert not client._token_path().exists()

    def test_safe_when_no_file_exists(self, client):
        client._invalidate_token()

        assert client._token is None


class FakeHttpResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class TestExpiredTokenRetry:
    """EGW00123 means KIS rejected the token as expired even though our
    cache (correctly, from its own point of view) still considered it
    valid - see _invalidate_token's docstring. _request() must refresh and
    retry rather than surface the raw error."""

    def test_retries_once_with_a_fresh_token_after_egw00123(self, client, monkeypatch):
        client._token = "stale-token"
        client._expires_at = time.time() + 3600
        client._write_token_file()
        monkeypatch.setattr(client, "_request_new_token", lambda: "fresh-token")

        responses = [
            FakeHttpResponse(500, {"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "expired"}),
            FakeHttpResponse(200, {"rt_cd": "0", "output": {"ok": True}}),
        ]
        seen_auth_headers = []

        def fake_request(method, url, headers=None, **kwargs):
            seen_auth_headers.append(headers["Authorization"])
            return responses.pop(0)

        monkeypatch.setattr(client._session, "request", fake_request)

        result = client.get("/some/path", tr_id="TEST")

        assert result == {"rt_cd": "0", "output": {"ok": True}}
        assert seen_auth_headers == ["Bearer stale-token", "Bearer fresh-token"]

    def test_gives_up_after_max_retries_of_persistent_egw00123(self, client, monkeypatch):
        client._token = "stale-token"
        client._expires_at = time.time() + 3600
        client._write_token_file()
        monkeypatch.setattr(client, "_request_new_token", lambda: "still-stale")
        monkeypatch.setattr(
            client._session, "request",
            lambda *a, **k: FakeHttpResponse(
                500, {"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "expired"}))

        with pytest.raises(KisApiError):
            client.get("/some/path", tr_id="TEST")


class TestRequestNewToken:
    def test_success_caches_in_memory_and_on_disk(self, client, monkeypatch):
        monkeypatch.setattr(
            client._session, "post",
            lambda *a, **k: FakeResponse({"access_token": "fresh-token", "expires_in": 86400}))

        token = client._request_new_token()

        assert token == "fresh-token"
        assert client._token == "fresh-token"
        assert client._read_token_file()[0] == "fresh-token"

    def test_http_failure_raises_kis_api_error(self, client, monkeypatch):
        import requests

        def raise_error(*a, **k):
            raise requests.ConnectionError("boom")

        monkeypatch.setattr(client._session, "post", raise_error)

        with pytest.raises(KisApiError):
            client._request_new_token()


class StubHoldingsClient:
    account = "isa"

    def __init__(self, output2):
        self._output2 = output2

    def holdings(self):
        return {"output1": [], "output2": [self._output2]}


class TestSnapshotCash:
    def test_cash_is_d2_settled_not_same_day_deposit(self):
        # The day of a net buy: dnca_tot_amt (D+0) hasn't moved yet, while
        # prvs_rcdl_excc_amt (D+2) already reflects the fills. Recording
        # D+0 made daily.py's cash check alert on the trade date and again,
        # with the opposite sign, on the settlement date.
        from quant import kis_client
        snap = kis_client.snapshot(StubHoldingsClient({
            "dnca_tot_amt": "5750194",
            "nxdy_excc_amt": "5750194",
            "prvs_rcdl_excc_amt": "4532999",
            "tot_evlu_amt": "16857838",
        }))
        assert str(snap.cash) == "4532999"
        assert str(snap.total) == "16857838"


class StubOverseasClient:
    account = "main"

    def holdings_overseas(self):
        return {"output1": [{
            "pdno": "AAPL", "prdt_name": "애플", "ccld_qty_smtl1": "1.00000000",
            "ovrs_now_pric1": "344.95500", "frcr_pchs_amt": "296.67000",
            "pchs_rmnd_wcrc_amt": "449010"}], "output3": {
            "tot_asst_amt": "33712224", "evlu_amt_smtl_amt": "28141686",
            "frcr_evlu_tota": "4981851", "tot_dncl_amt": "588687"}}

    def account_assets(self):
        return assets_response({})


class TestSnapshotOverseas:
    def test_shared_krw_deposit_is_left_to_the_domestic_snapshot(self):
        # 통합증거금: tot_asst_amt includes the KRW deposit that
        # snapshot() records for kis-main - counting it here too inflated
        # the combined total by that amount (live figures, 2026-10-23).
        from quant import kis_client
        snap = kis_client.snapshot_overseas(StubOverseasClient())
        assert str(snap.total) == "33123537"
        assert str(snap.cash) == "4981851"

    def test_positions_carry_usd_and_krw_cost(self):
        from quant import kis_client
        [p] = kis_client.snapshot_overseas(StubOverseasClient()).positions
        assert (p["cost"], p["cost_krw"]) == ("296.67000", "449010")


def assets_response(amounts: dict[int, int]) -> dict:
    """CTRP6548R output1: 20 rows, evlu_amt set for the given row indexes."""
    return {"output1": [{"evlu_amt": str(amounts.get(i, 0))} for i in range(20)]}


class StubAssetsOverseasClient(StubOverseasClient):
    def __init__(self, assets):
        self._assets = assets

    def account_assets(self):
        if isinstance(self._assets, Exception):
            raise self._assets
        return self._assets


class TestSnapshotOverseasUsdProducts:
    def test_usd_note_counts_as_usd_cash(self):
        # 2026-12-01 live: $2,500 외화발행어음 shows only in CTRP6548R row 7
        # (3,334,250 = 2,500 x 1,333.7), in no balance endpoint.
        from quant import kis_client
        snap = kis_client.snapshot_overseas(StubAssetsOverseasClient(
            assets_response({7: 3334250, 8: 28141686, 16: 4981851, 17: 588687})))
        assert str(snap.total) == str(33123537 + 3334250)
        assert str(snap.cash) == str(4981851 + 3334250)
        assert snap.warnings == ()

    def test_assets_failure_keeps_balance_snapshot_and_warns(self):
        from quant import kis_client
        snap = kis_client.snapshot_overseas(
            StubAssetsOverseasClient(RuntimeError("boom")))
        assert str(snap.total) == "33123537"
        assert len(snap.warnings) == 1


class StubMainClient(StubHoldingsClient):
    account = "main"

    def __init__(self, output2, assets):
        super().__init__(output2)
        self._assets = assets

    def account_assets(self):
        if isinstance(self._assets, Exception):
            raise self._assets
        return self._assets


class TestSnapshotMain:
    CASH_ONLY = {"prvs_rcdl_excc_amt": "588687", "tot_evlu_amt": "588687"}
    # USD note, overseas stock, foreign cash, KRW cash: all counted elsewhere
    COUNTED = {7: 3334250, 8: 27971927, 16: 2099337, 17: 588687, 19: 33994201}

    def snap(self, output2, amounts):
        from quant import kis_client
        return kis_client.snapshot_main(
            StubMainClient(output2, assets_response(amounts)))

    def test_nothing_uncounted_leaves_snapshot_unchanged(self):
        snap = self.snap(self.CASH_ONLY, self.COUNTED)
        assert (str(snap.total), str(snap.cash)) == ("588687", "588687")
        assert snap.warnings == ()

    def test_domestic_stocks_row_is_netted_out(self):
        # stock value 1,000,000 sits in some unclassified row - already in
        # snapshot()'s total via tot_evlu_amt, so nothing is added
        snap = self.snap({"prvs_rcdl_excc_amt": "588687", "tot_evlu_amt": "1588687"},
                         {**self.COUNTED, 0: 1000000})
        assert str(snap.total) == "1588687"
        assert snap.warnings == ()

    def test_unknown_product_added_as_krw_and_warned(self):
        snap = self.snap(self.CASH_ONLY, {**self.COUNTED, 2: 5000000})
        assert str(snap.total) == str(588687 + 5000000)
        assert str(snap.cash) == "588687"
        assert "[2]" in snap.warnings[0]

    def test_assets_failure_keeps_balance_snapshot_and_warns(self):
        from quant import kis_client
        snap = kis_client.snapshot_main(
            StubMainClient(self.CASH_ONLY, RuntimeError("boom")))
        assert str(snap.total) == "588687"
        assert len(snap.warnings) == 1


class StubDividendClient:
    def get(self, path, tr_id, params):
        return {"output1": [
            {"record_date": "20260930", "per_sto_divi_amt": "61", "divi_pay_dt": "2026/10/02"},
            {"record_date": "20261231", "per_sto_divi_amt": "0", "divi_pay_dt": ""}]}


class TestDividendSchedule:
    def test_normalises_both_date_formats_and_keeps_unset_amounts(self):
        from datetime import date
        from decimal import Decimal

        from quant import kis_client
        rows = kis_client.dividend_schedule(StubDividendClient(), "091170",
                                            from_date=date(2026, 9, 1),
                                            to_date=date(2027, 1, 31))
        assert rows == [
            {"record_date": "2026-09-30", "amount": Decimal("61"), "pay_date": "2026-10-02"},
            {"record_date": "2026-12-31", "amount": Decimal("0"), "pay_date": None}]


class StubPeriodProfitClient:
    """Returns >20 rows (KIOK0500) for any window longer than one month."""
    cano, acnt_prdt_cd = "1", "01"

    def __init__(self):
        self.windows = []

    def get(self, path, tr_id, params):
        start, end = params["INQR_STRT_DT"], params["INQR_END_DT"]
        self.windows.append((start, end))
        if start < "20260901" < end or start <= "20260917" <= end and start < "20260901":
            return {"msg_cd": "KIOK0500", "output1": []}
        rows = [] if not start <= "20260917" <= end else [{
            "trad_day": "20260917", "ovrs_pdno": "ETN", "ovrs_item_name": "이턴",
            "slcl_qty": "12", "frcr_pchs_amt1": "4758.20880",
            "frcr_sll_amt_smtl1": "4978.560000", "stck_sll_tlex": "7.5700",
            "ovrs_rlzt_pfls_amt": "212.78120", "frst_bltn_exrt": "1368.30000000"}]
        return {"msg_cd": "KIOK0510", "output1": rows}


class TestOverseasRealized:
    def test_splits_incomplete_windows_and_parses_rows(self):
        from datetime import date
        from decimal import Decimal

        from quant import kis_client
        client = StubPeriodProfitClient()
        rows = kis_client.overseas_realized(client, date(2026, 1, 1), date(2026, 10, 23))

        assert len(client.windows) > 1
        assert rows == [{"date": "2026-09-17", "symbol": "ETN", "name": "이턴", "qty": 12,
                         "cost": Decimal("4758.20880"), "proceeds": Decimal("4978.560000"),
                         "fee": Decimal("7.5700"), "pnl": Decimal("212.78120"),
                         "rate": Decimal("1368.30000000")}]

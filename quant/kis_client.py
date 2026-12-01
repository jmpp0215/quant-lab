"""Korea Investment & Securities (KIS) Open API client."""

import fcntl
import json
import logging
import os
import random
import time
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from quant import broker, storage

KST = ZoneInfo("Asia/Seoul")

load_dotenv()

BASE_URL = "https://openapi.koreainvestment.com:9443"
MAX_RETRIES = 3
BACKOFF_BASE = 1.0
# Per-account token cache, shared across processes: KIS tokens are valid
# 24h but cap issuance at once/minute per account, and the in-memory cache
# on a KisClient instance doesn't survive past one script's process - every
# separate cron entry point (daily.py, check_due.py, ...) used to re-issue
# a fresh token every run even when yesterday's was still good, which is
# harmless when runs are spread through the day but hits the once/minute
# cap when two scripts happen to run close together.
TOKEN_DIR = Path(__file__).parent.parent / "data"
log = logging.getLogger(__name__)


class KisApiError(Exception):
    """Wraps the error envelope returned by the KIS API (rt_cd/msg_cd/msg1)."""

    def __init__(self, status: int, rt_cd: str, msg_cd: str, message: str) -> None:
        self.status = status
        self.rt_cd = rt_cd
        self.msg_cd = msg_cd
        self.message = message
        super().__init__(f"[{status} rt_cd={rt_cd} {msg_cd}] {message}")


class KisClient:
    def __init__(self, account: str) -> None:
        # Each account (main, isa, ...) has its own app key/secret and thus
        # its own token, so both credentials and the token cache live on
        # the instance rather than at module scope.
        self.account = account
        prefix = f"KIS_{account.upper()}"
        self.app_key = os.environ[f"{prefix}_APP_KEY"]
        self.app_secret = os.environ[f"{prefix}_APP_SECRET"]
        self.cano = os.environ[f"{prefix}_CANO"]
        self.acnt_prdt_cd = os.environ[f"{prefix}_ACNT_PRDT_CD"]
        self.dry_run = os.getenv("KIS_DRY_RUN", "true").lower() != "false"
        self._token: str | None = None
        self._expires_at: float = 0.0
        self._session = requests.Session()

    def _token_path(self) -> Path:
        return TOKEN_DIR / f"kis_token_{self.account}.json"

    def _read_token_file(self) -> tuple[str, float] | None:
        """(token, expires_at) from this account's cache file, or None if
        the file is missing, unreadable, or already expired."""
        try:
            data = json.loads(self._token_path().read_text())
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None
        expires_at = data.get("expires_at", 0)
        if time.time() >= expires_at or "token" not in data:
            return None
        return data["token"], expires_at

    def _write_token_file(self) -> None:
        # Write to a temp file and rename into place - the rename is atomic
        # on POSIX, so a concurrent reader never sees a half-written file.
        # 0600: this file holds a live bearer token, same sensitivity as
        # the app secret it was minted from.
        path = self._token_path()
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps({"token": self._token, "expires_at": self._expires_at}))
        os.chmod(tmp_path, 0o600)
        tmp_path.replace(path)

    def _invalidate_token(self) -> None:
        """Drop this account's cached token (memory + file) so the next
        _get_token() call is forced to issue a fresh one.

        KIS can reject a token as expired/invalid (EGW00123) before our
        locally computed expires_at says it should - observed live
        2026-09-18, file cache said valid for another ~2h but the server
        had already invalidated it. Cause unconfirmed (KIS may only honour
        the most recently issued token per appkey), so this treats it as
        something that can happen rather than chasing the root cause.
        """
        self._token, self._expires_at = None, 0.0
        try:
            self._token_path().unlink()
        except FileNotFoundError:
            pass

    def _get_token(self) -> str:
        # 1. In-memory cache - cheapest, valid for this process's lifetime.
        if self._token and time.time() < self._expires_at:
            return self._token

        # 2. Cross-process file cache - another script (or an earlier run
        # of this one) may have issued a still-valid token within the last
        # 24h.
        cached = self._read_token_file()
        if cached:
            self._token, self._expires_at = cached
            return self._token

        # 3. Neither is valid - issue a new one under a file lock so two
        # processes racing to refresh at the same time don't both hit
        # KIS's once-per-minute issuance cap.
        return self._issue_token_locked()

    def _issue_token_locked(self) -> str:
        TOKEN_DIR.mkdir(parents=True, exist_ok=True)
        lock_path = self._token_path().with_suffix(".lock")
        with open(lock_path, "w") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                # Double-checked: another process may have refreshed the
                # file while we were waiting for the lock.
                cached = self._read_token_file()
                if cached:
                    self._token, self._expires_at = cached
                    return self._token
                return self._request_new_token()
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _request_new_token(self) -> str:
        try:
            response = self._session.post(
                f"{BASE_URL}/oauth2/tokenP",
                headers={"Content-Type": "application/json; charset=UTF-8"},
                json={
                    "grant_type": "client_credentials",
                    "appkey": self.app_key,
                    "appsecret": self.app_secret,
                },
                timeout=10,
            )
            response.raise_for_status()
        except requests.RequestException as e:
            # Surface as the same typed error every other KIS call raises,
            # so callers catch it instead of a bare requests exception.
            status = getattr(e.response, "status_code", 0)
            body = getattr(e.response, "text", "") or str(e)
            raise KisApiError(status, "auth", "auth",
                              f"token request failed: {body[:200]}") from e

        body = response.json()
        self._token = body["access_token"]
        # Refresh 60s early to avoid using a token that expires mid-request.
        self._expires_at = time.time() + int(body["expires_in"]) - 60
        log.info("access token issued, expires_in=%s", body["expires_in"])
        self._write_token_file()
        return self._token

    def _request(self, method: str, path: str, tr_id: str, *,
                 params: dict | None = None,
                 body: dict | None = None) -> dict:
        headers = {
            "Content-Type": "application/json; charset=UTF-8",
            "Authorization": f"Bearer {self._get_token()}",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
            "tr_id": tr_id,
            "custtype": "P",
        }

        # Retrying a POST can duplicate an order, so only GET retries on
        # network errors. Both retry on 429, which means nothing was processed.
        retry_network = method == "GET"

        for attempt in range(MAX_RETRIES + 1):
            try:
                response = self._session.request(
                    method,
                    f"{BASE_URL}{path}",
                    headers=headers,
                    params=params,
                    json=body,
                    timeout=15,
                )
            except (requests.Timeout, requests.ConnectionError) as e:
                if not retry_network or attempt == MAX_RETRIES:
                    raise
                delay = self._backoff(attempt)
                log.warning("%s %s network error (%s), retry in %.1fs",
                            method, path, type(e).__name__, delay)
                time.sleep(delay)
                continue

            log.debug("%s %s -> %d", method, path, response.status_code)

            if response.status_code == 429 and attempt < MAX_RETRIES:
                delay = self._retry_after(response) or self._backoff(attempt)
                log.warning("%s %s rate limited, retry in %.1fs",
                            method, path, delay)
                time.sleep(delay)
                continue

            if response.status_code >= 400:
                # KIS's own per-second throttle surfaces as a 500 with
                # rt_cd=1 EGW00201, not a 429 - same "nothing was
                # processed" case as 429, so it gets the same backoff/retry.
                try:
                    error_body = response.json()
                except ValueError:
                    error_body = {}
                if error_body.get("msg_cd") == "EGW00201" and attempt < MAX_RETRIES:
                    delay = self._backoff(attempt)
                    log.warning("%s %s rate limited (EGW00201), retry in %.1fs",
                                method, path, delay)
                    time.sleep(delay)
                    continue
                # EGW00123: KIS rejected the token as expired even though
                # our cache thought it was still good (see
                # _invalidate_token). Nothing was processed on this
                # request - it never got past authentication - so a retry
                # here is safe for POSTs too, unlike the network-error
                # retry above.
                if error_body.get("msg_cd") == "EGW00123" and attempt < MAX_RETRIES:
                    log.warning("%s %s token rejected as expired (EGW00123), "
                                "refreshing and retrying", method, path)
                    self._invalidate_token()
                    headers["Authorization"] = f"Bearer {self._get_token()}"
                    continue
                self._raise_for_error(method, path, response)

            payload = response.json()
            # KIS returns HTTP 200 even for business-logic failures; rt_cd
            # in the body is the real success/failure signal ("0" = ok).
            if payload.get("rt_cd") not in (None, "0"):
                self._raise_for_error(method, path, response)

            return payload

        raise RuntimeError("unreachable: retry loop exited without returning")

    @staticmethod
    def _raise_for_error(method: str, path: str,
                          response: requests.Response) -> None:
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        log.error(
            "%s %s failed: %d rt_cd=%s %s %s",
            method, path, response.status_code,
            payload.get("rt_cd"), payload.get("msg_cd"), payload.get("msg1"),
        )
        raise KisApiError(
            status=response.status_code,
            rt_cd=payload.get("rt_cd", "unknown"),
            msg_cd=payload.get("msg_cd", "unknown"),
            message=payload.get("msg1", response.text[:200]),
        )

    @staticmethod
    def _backoff(attempt: int) -> float:
        """Exponential backoff with jitter to avoid synchronised retries."""
        return BACKOFF_BASE * (2 ** attempt) + random.uniform(0, 0.5)

    @staticmethod
    def _retry_after(response: requests.Response) -> float | None:
        """Honour the server's Retry-After header when present."""
        value = response.headers.get("Retry-After")
        if not value:
            return None
        try:
            return float(value)
        except ValueError:
            return None

    def get(self, path: str, tr_id: str, params: dict | None = None) -> dict:
        return self._request("GET", path, tr_id, params=params)

    def post(self, path: str, tr_id: str, body: dict) -> dict:
        return self._request("POST", path, tr_id, body=body)

    def create_order(self, symbol: str, side: str, order_type: str,
                     quantity: int, price: str | None = None) -> dict:
        """Place a domestic stock cash order. Blocked unless KIS_DRY_RUN is
        explicitly false."""
        tr_id = {"BUY": "TTTC0802U", "SELL": "TTTC0801U"}[side]
        ord_dvsn = {"LIMIT": "00", "MARKET": "01"}[order_type]

        body = {
            "CANO": self.cano,
            "ACNT_PRDT_CD": self.acnt_prdt_cd,
            "PDNO": symbol,
            "ORD_DVSN": ord_dvsn,
            "ORD_QTY": str(quantity),
            "ORD_UNPR": price if order_type == "LIMIT" else "0",
        }

        if self.dry_run:
            log.warning("[DRY RUN] order not sent: %s (tr_id=%s)", body, tr_id)
            return {"dryRun": True, "request": body}

        log.info("placing order: %s (tr_id=%s)", body, tr_id)
        return self.post("/uapi/domestic-stock/v1/trading/order-cash",
                         tr_id, body)

    def create_order_overseas(self, symbol: str, side: str, quantity: int,
                              price: str, exchange: str) -> dict:
        """Place a US-listed limit order. Blocked unless KIS_DRY_RUN is
        explicitly false.

        Regular session only - the day session (미국주간거래) is a
        different endpoint with its own tr_id pair
        (/uapi/overseas-stock/v1/trading/daytime-order, TTTS6036U/
        TTTS6037U), not implemented here.

        Limit orders only, like create_order(): a market order has no
        price ceiling, and unlike domestic, US regular-session buys don't
        even have a market-order code (00 지정가/32 LOO/34 LOC only) - so
        there is no order_type to make symmetric with sell in the first
        place.

        price is passed through as given (e.g. "145.00"); KIS's actual
        tick/precision rules per price band are not documented anywhere
        this could confirm them, so nothing here rounds or validates it -
        unlike create_order(), which can check against known KRX ticks.
        """
        if exchange not in ("NASD", "NYSE", "AMEX"):
            raise ValueError(
                f"exchange must be NASD/NYSE/AMEX, got {exchange!r}")

        tr_id = {"BUY": "TTTT1002U", "SELL": "TTTT1006U"}[side]
        body = {
            "CANO": self.cano,
            "ACNT_PRDT_CD": self.acnt_prdt_cd,
            "OVRS_EXCG_CD": exchange,
            "PDNO": symbol,
            "ORD_QTY": str(quantity),
            "OVRS_ORD_UNPR": price,
            "ORD_DVSN": "00",
            "SLL_TYPE": "00" if side == "SELL" else "",
            "ORD_SVR_DVSN_CD": "0",
            "CTAC_TLNO": "",
            "MGCO_APTM_ODNO": "",
        }

        if self.dry_run:
            log.warning("[DRY RUN] overseas order not sent: %s (tr_id=%s)",
                       body, tr_id)
            return {"dryRun": True, "request": body}

        log.info("placing overseas order: %s (tr_id=%s)", body, tr_id)
        return self.post("/uapi/overseas-stock/v1/trading/order",
                         tr_id, body)

    def list_orders(self) -> dict:
        """Domestic stock uncleared/cancelable orders (tr_id: TTTC8036R)."""
        return self.get(
            "/uapi/domestic-stock/v1/trading/inquire-psbl-rvsecncl",
            tr_id="TTTC8036R",
            params={
                "CANO": self.cano,
                "ACNT_PRDT_CD": self.acnt_prdt_cd,
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
                "INQR_DVSN_1": "0",  # 0: 전체
                "INQR_DVSN_2": "0",  # 0: 전체
            },
        )

    def cancel_order(self, orgn_odno: str, quantity: int = 0, branch_id: str = "") -> dict:
        """Cancel an uncleared domestic stock order (tr_id: TTTC0803U).
        
        branch_id (KRX_FWDG_ORD_ORGNO) is often returned as 'ord_gno_brno' in list_orders.
        """
        body = {
            "CANO": self.cano,
            "ACNT_PRDT_CD": self.acnt_prdt_cd,
            "KRX_FWDG_ORD_ORGNO": branch_id,
            "ORGN_ODNO": orgn_odno,
            "ORD_DVSN": "00",            # required
            "RVSE_CNCL_DVSN_CD": "02",   # 02: 취소
            "ORD_QTY": str(quantity),
            "ORD_UNPR": "0",
            "QTY_ALL_ORD_YN": "Y" if quantity == 0 else "N",
        }
        
        if self.dry_run:
            log.warning("[DRY RUN] cancel not sent: %s (tr_id=TTTC0803U)", body)
            return {"dryRun": True, "request": body}

        log.info("canceling order %s: %s (tr_id=TTTC0803U)", orgn_odno, body)
        return self.post("/uapi/domestic-stock/v1/trading/order-rvsecncl",
                         "TTTC0803U", body)

    def price(self, symbol: str) -> dict:
        """Domestic stock current price (tr_id: FHKST01010100)."""
        return self.get(
            "/uapi/domestic-stock/v1/quotations/inquire-price",
            tr_id="FHKST01010100",
            params={
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": symbol,
            },
        )

    def daily_chart(self, symbol: str, start: str, end: str, *,
                    adjusted: bool = False) -> dict:
        """Domestic daily OHLCV over a date range (국내주식기간별시세,
        tr_id: FHKST03010100). `start`/`end` are YYYYMMDD.

        The response's "output2" is the daily array, newest first, each row
        carrying stck_bsop_date / stck_clpr / stck_oprc / stck_hgpr /
        stck_lwpr / acml_vol / acml_tr_pbmn / flng_cls_code (all strings).
        The endpoint returns at most 100 rows and has no continuation
        cursor (no tr_cont): to reach further back, call again with `end`
        set just before the oldest date received - candles.fetch_kis()
        does this.

        adjusted=True sends FID_ORG_ADJ_PRC="0" (수정주가), which tracks
        Toss's candle series to within a won or two over 300 days of 102110
        (verified live 2026-09-10). adjusted=False ("1", 원주가) diverges by
        the cumulative distribution factor going back (~1.4% at 15 months),
        so candles.fetch_kis uses adjusted=True to stay interchangeable
        with the Toss path. Mid-session the endpoint also returns today's
        forming row with the current price as stck_clpr; callers exclude it
        the same way the Toss path does (candles.get's include_today).
        """
        return self.get(
            "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
            tr_id="FHKST03010100",
            params={
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": symbol,
                "FID_INPUT_DATE_1": start,
                "FID_INPUT_DATE_2": end,
                "FID_PERIOD_DIV_CODE": "D",
                "FID_ORG_ADJ_PRC": "0" if adjusted else "1",
            },
        )

    def holidays(self, bass_dt: str) -> dict:
        """Domestic exchange holiday calendar (국내휴장일조회, tr_id:
        CTCA0903R). `bass_dt` is YYYYMMDD.

        "output" is a list of days starting at `bass_dt`, each with
        bass_dt / wday_dvsn_cd (01=Sun..07=Sat) / bzdy_yn (bank business
        day) / tr_day_yn / opnd_yn (KRX open that day, 'Y'/'N') /
        sttl_day_yn. Verified live 2026-09-11: weekends are opnd_yn 'N'.
        The response paginates (tr_cont) but the first page covers ~3
        weeks, so a caller checking one date reads output[0].
        """
        return self.get(
            "/uapi/domestic-stock/v1/quotations/chk-holiday",
            tr_id="CTCA0903R",
            params={"BASS_DT": bass_dt, "CTX_AREA_NK": "", "CTX_AREA_FK": ""},
        )

    def orderbook(self, symbol: str) -> dict:
        """Domestic stock orderbook / asking price (tr_id: FHKST01010200)."""
        return self.get(
            "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
            tr_id="FHKST01010200",
            params={
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": symbol,
            },
        )

    def orderbook_overseas(self, symbol: str, exchange: str = "NAS") -> dict:
        """Overseas stock orderbook / asking price (tr_id: HHDFS76200100)."""
        return self.get(
            "/uapi/overseas-price/v1/quotations/inquire-asking-price",
            tr_id="HHDFS76200100",
            params={
                "AUTH": "",
                "EXCD": exchange,
                "SYMB": symbol,
            },
        )

    def price_detail_overseas(self, symbol: str, exchange: str = "NAS") -> dict:
        """Overseas stock current-price detail incl. valuation ratios
        (해외주식 현재가상세, tr_id: HHDFS76200200). Response body's "output"
        carries perx/pbrx/epsx/bpsx/tomv/shar/tvol/last among other fields -
        confirmed against koreainvestment/open-trading-api's official
        price_detail.py sample.

        Note: overseas quote endpoints require a live (실전) account -
        confirmed unusable against a paper-trading (모의투자) account.
        """
        return self.get(
            "/uapi/overseas-price/v1/quotations/price-detail",
            tr_id="HHDFS76200200",
            params={
                "AUTH": "",
                "EXCD": exchange,
                "SYMB": symbol,
            },
        )

    def daily_price_overseas(self, symbol: str, exchange: str = "NAS",
                             end_ymd: str = "") -> dict:
        """Overseas daily bars, 100 per call, newest first, ending at
        `end_ymd` (YYYYMMDD; "" = today) (해외주식 기간별시세, tr_id:
        HHDFS76240000). Response body's "output2" is a list of {xymd, clos,
        open, high, low, tvol, ...}. MODP=1 returns split-adjusted prices -
        verified live 2026-10-20 across AMZN's 2022-06-06 20:1 split (volume
        is not adjusted). Today's row is the in-progress session.
        """
        return self.get(
            "/uapi/overseas-price/v1/quotations/dailyprice",
            tr_id="HHDFS76240000",
            params={
                "AUTH": "",
                "EXCD": exchange,
                "SYMB": symbol,
                "GUBN": "0",
                "BYMD": end_ymd,
                "MODP": "1",
            },
        )

    def news_title_overseas(self, symbol: str = "", nation_cd: str = "US",
                             exchange_cd: str = "", data_dt: str = "",
                             data_tm: str = "", cts: str = "") -> dict:
        """해외뉴스종합(제목) headlines (tr_id: HHPSTH60100C1). Response body's
        "outblock1" is a list of {title, data_dt, data_tm, source, symb,
        symb_name, news_key, ...}. Confirmed against
        koreainvestment/open-trading-api's official news_title.py sample.
        """
        return self.get(
            "/uapi/overseas-price/v1/quotations/news-title",
            tr_id="HHPSTH60100C1",
            params={
                "INFO_GB": "",
                "CLASS_CD": "",
                "NATION_CD": nation_cd,
                "EXCHANGE_CD": exchange_cd,
                "SYMB": symbol,
                "DATA_DT": data_dt,
                "DATA_TM": data_tm,
                "CTS": cts,
            },
        )

    def brknews_title_overseas(self, symbol: str = "") -> dict:
        """해외속보(제목) headlines, up to 100 most recent (tr_id:
        FHKST01011801). Response body's "output" is a list of
        {hts_pbnt_titl_cntt (headline), data_dt, data_tm, dorg (source),
        iscd1..iscd10 (related symbols), ...}. Confirmed against
        koreainvestment/open-trading-api's official brknews_title.py sample.
        """
        return self.get(
            "/uapi/overseas-price/v1/quotations/brknews-title",
            tr_id="FHKST01011801",
            params={
                "FID_NEWS_OFER_ENTP_CODE": "0",
                "FID_COND_SCR_DIV_CODE": "11801",
                "FID_COND_MRKT_CLS_CODE": "",
                "FID_INPUT_ISCD": symbol,
                "FID_TITL_CNTT": "",
                "FID_INPUT_DATE_1": "",
                "FID_INPUT_HOUR_1": "",
                "FID_RANK_SORT_CLS_CODE": "",
                "FID_INPUT_SRNO": "",
            },
        )

    def holdings(self) -> dict:
        """Domestic stock balance inquiry (실전 tr_id: TTTC8434R)."""
        return self.get(
            "/uapi/domestic-stock/v1/trading/inquire-balance",
            tr_id="TTTC8434R",
            params={
                "CANO": self.cano,
                "ACNT_PRDT_CD": self.acnt_prdt_cd,
                "AFHR_FLPR_YN": "N",
                "OFL_YN": "",
                "INQR_DVSN": "02",
                "UNPR_DVSN": "01",
                "FUND_STTL_ICLD_YN": "N",
                "FNCG_AMT_AUTO_RDPT_YN": "N",
                "PRCS_DVSN": "01",
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
            },
        )

    def buying_power(self, symbol: str, price: str) -> dict:
        """Order-possible cash inquiry / 매수가능조회 (tr_id: TTTC8908R).

        Verified live on 2026-08-26 against kis-isa, which had sold 5
        symbols the previous day (holdings left only 현대차): the response
        carried both ord_psbl_cash and nrcvb_buy_amt, and they are NOT
        interchangeable -

        - output.ord_psbl_cash was 142,107, identical to holdings()'s
          dnca_tot_amt to the won. It does not reflect the prior day's
          12,693,752 KRW of unsettled sell proceeds at all - despite the
          name, it is a same-day-settled-cash figure like dnca_tot_amt, not
          a post-sell buying-power one. This was the field used here
          originally, which would have undersized a same-day rebuy by
          about 99%.
        - output.nrcvb_buy_amt ("미수없는매수가능금액") was 12,683,594,
          which does include those proceeds: holdings().dnca_tot_amt +
          bfdy_sll_amt - bfdy_tlex_amt = 142,107 + 12,693,752 - 14,945 =
          12,820,914 (nxdy_excc_amt, the D+1-settled total); nrcvb_buy_amt
          sits 137,320 KRW below that, a gap that held fixed across three
          re-queries with different symbol/price pairs. So it is an
          account-level cash figure like ord_psbl_cash, not order-specific,
          and the 137,320 buffer's exact source is unconfirmed but
          conservative (understates rather than overstates what is
          actually spendable) - safe to trade against as-is.

        nrcvb_buy_amt is therefore what available_cash() below reads. The
        endpoint is shaped around one symbol/price (it also returns that
        symbol's nrcvb_buy_qty at that price), but the KRW amount fields
        are account-level, not specific to the symbol passed - confirmed
        by the same re-query test above.
        """
        return self.get(
            "/uapi/domestic-stock/v1/trading/inquire-psbl-order",
            tr_id="TTTC8908R",
            params={
                "CANO": self.cano,
                "ACNT_PRDT_CD": self.acnt_prdt_cd,
                "PDNO": symbol,
                "ORD_UNPR": price,
                "ORD_DVSN": "00",
                "CMA_EVLU_AMT_ICLD_YN": "N",
                "OVRS_ICLD_YN": "N",
            },
        )

    def daily_orders(self, start: str, end: str, odno: str = "") -> dict:
        """Orders and their fills over a date range (tr_id: TTTC8001R).

        Dates are YYYYMMDD. Rows carry tot_ccld_qty and avg_prvs but no
        commission or tax - KIS does not return per-order fees here. odno
        narrows the result to one order, which keeps it on the first page
        (this client does not follow tr_cont pagination).
        """
        return self.get(
            "/uapi/domestic-stock/v1/trading/inquire-daily-ccld",
            tr_id="TTTC8001R",
            params={
                "CANO": self.cano,
                "ACNT_PRDT_CD": self.acnt_prdt_cd,
                "INQR_STRT_DT": start,
                "INQR_END_DT": end,
                "SLL_BUY_DVSN_CD": "00",
                "INQR_DVSN": "00",
                "PDNO": "",
                "CCLD_DVSN": "00",
                "ORD_GNO_BRNO": "",
                "ODNO": odno,
                "INQR_DVSN_3": "00",
                "INQR_DVSN_1": "",
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
            },
        )

    def holdings_overseas(self) -> dict:
        """Overseas stock balance inquiry (실전 tr_id: CTRP6504R)."""
        return self.get(
            "/uapi/overseas-stock/v1/trading/inquire-present-balance",
            tr_id="CTRP6504R",
            params={
                "CANO": self.cano,
                "ACNT_PRDT_CD": self.acnt_prdt_cd,
                "WCRC_FRCR_DVSN_CD": "02",  # 01: KRW, 02: USD
                "NATN_CD": "840",           # US
                "TR_MKET_CD": "00",         # All markets
                "INQR_DVSN_CD": "00",       # 00: 전체
            },
        )

    def account_assets(self) -> dict:
        """Whole-account assets by product type (투자계좌자산현황조회, tr_id:
        CTRP6548R) - the only endpoint found that shows products outside the
        stock balances, e.g. a USD 발행어음. See ASSET_ROW_* for the rows."""
        return self.get(
            "/uapi/domestic-stock/v1/trading/inquire-account-balance",
            tr_id="CTRP6548R",
            params={"CANO": self.cano, "ACNT_PRDT_CD": self.acnt_prdt_cd,
                    "INQR_DVSN_1": "", "BSPR_BF_DT_APLY_YN": ""},
        )


# CTRP6548R output1 rows, by position: the response has no product name or
# currency field, and no query option adds one (all INQR_DVSN_1 x
# BSPR_BF_DT_APLY_YN combinations returned the same 20 rows, 2026-12-01).
# Rows below were identified live on 2026-12-01 by matching amounts:
ASSET_ROW_OVERSEAS_STOCK = 8   # = CTRP6504R evlu_amt_smtl_amt (27,971,927)
ASSET_ROW_FOREIGN_CASH = 16    # = CTRP6504R frcr_evlu_tota (2,099,337)
ASSET_ROW_KRW_CASH = 17        # = tot_dncl_amt, kis-main's cash (588,687)
ASSET_ROW_TOTAL = 19           # = output2.tot_asst_amt (33,994,201)
# Rows holding USD products the balance endpoints don't show, in KRW at
# today's rate - row 7 is the 외화발행어음 수시물: $2,500 bought 2026-12-01
# = 3,334,250 at 1,333.7. Folded into kis-main-overseas cash, which the
# tracker already treats as USD (moves with the rate, not a transfer).
ASSET_ROWS_USD = (7,)
# Domestic stocks are among the remaining rows (which one is unverified - no
# domestic stock was held on 2026-12-01), so snapshot_main nets them out by
# amount rather than by row.
_ASSET_ROWS_COUNTED = {ASSET_ROW_OVERSEAS_STOCK, ASSET_ROW_FOREIGN_CASH,
                       ASSET_ROW_KRW_CASH, ASSET_ROW_TOTAL, *ASSET_ROWS_USD}


def _asset_rows(client: "KisClient") -> list[Decimal]:
    return [Decimal(row["evlu_amt"])
            for row in client.account_assets().get("output1", [])]


def snapshot(client: "KisClient") -> storage.AccountSnapshot:
    """Current holdings and cash, in the common cross-broker shape.

    Unlike toss_client.snapshot() (which has no broker-reported total and
    derives one as cash + sum(position value)), this trusts KIS's own
    output2.tot_evlu_amt rather than recomputing it. The two are not
    interchangeable: on a day with same-day trading, dnca_tot_amt (cash)
    lags because a same-day buy hasn't settled out of it yet, while
    tot_evlu_amt already reflects it - cash + position value would then
    overstate the account by roughly the day's unsettled trade notional.
    So a Toss-account total and a KIS-account total are computed by two
    different methods; simply summing totals across accounts for a
    combined-asset view should account for that rather than assume both
    numbers mean exactly the same thing.

    cash is prvs_rcdl_excc_amt (D+2 정산 예수금), not dnca_tot_amt. KRX
    settles T+2, and dnca_tot_amt only moves on the settlement day - so
    daily.py's unexplained-cash check, which nets fills on their execution
    date, alerted twice per trade with opposite signs (kis-isa 2026-09-01
    +5,458,393 / 09-03 -5,458,670; 10-01 +1,217,195, exactly that day's net
    fills). The three output2 cash fields are a settlement ladder:
    dnca_tot_amt (D+0) -> nxdy_excc_amt (D+1, adds yesterday's trades -
    verified live 2026-08-26, see buying_power()) -> prvs_rcdl_excc_amt
    (D+2, adds today's too), and tot_evlu_amt = scts_evlu_amt +
    prvs_rcdl_excc_amt (2026-10-06 live, no pending trades: all three cash
    fields 4,546,598, 12,323,598 + 4,546,598 = 16,870,196).
    """
    resp = client.holdings()
    output2 = (resp.get("output2") or [{}])[0]

    positions = [
        {"symbol": item["pdno"], "name": item["prdt_name"],
         "qty": int(item["hldg_qty"]), "price": item["prpr"]}
        for item in resp.get("output1", [])
        if int(item.get("hldg_qty", 0)) > 0
    ]
    cash = Decimal(output2.get("prvs_rcdl_excc_amt", "0"))
    total = Decimal(output2.get("tot_evlu_amt", "0"))
    return storage.AccountSnapshot(account=f"kis-{client.account}", currency="KRW",
                                   total=total, cash=cash, positions=positions)


def snapshot_main(client: "KisClient") -> storage.AccountSnapshot:
    """snapshot() plus any product CTRP6548R shows that no balance endpoint
    does and ASSET_ROWS_USD doesn't claim (an OTC bond, RP, fund...).

    Such an amount is added to total as KRW and reported as a warning every
    day until its row is classified - currency can't be read from the
    response. kis-main only: kis-isa keeps plain snapshot(), since its
    snapshot feeds tranche sizing.
    """
    snap = snapshot(client)
    try:
        rows = _asset_rows(client)
    except Exception as e:  # keep the balance-only snapshot rather than none
        return replace(snap, warnings=(f"자산현황 조회 실패, 기타 금융상품 빠짐: {e}",))
    other_rows = [i for i, v in enumerate(rows) if i not in _ASSET_ROWS_COUNTED and v]
    # total - cash is the domestic stock value, which sits in one of those rows
    other = sum(rows[i] for i in other_rows) - (snap.total - snap.cash)
    if not other:
        return snap
    return replace(snap, total=snap.total + other, warnings=(
        f"분류 안 된 금융상품 {other:,}원 (자산현황 줄 {other_rows}) 원화로 합산함, "
        f"통화 분류 필요",))


def snapshot_overseas(client: "KisClient") -> storage.AccountSnapshot:
    """Current overseas holdings and cash, in the common cross-broker shape.

    Similar to domestic snapshot(), this trusts KIS's broker-reported total
    (output3.tot_asst_amt) instead of summing position values and cash.
    This is necessary because unsettled trades (like same-day buys) tie up
    cash but aren't fully reflected in the base cash balance until settlement,
    so simply summing output1 (positions) + output2 (cash) would overstate
    total assets by the unsettled trade notional.

    Note: output3.tot_asst_amt is provided in KRW, whereas output1 positions
    are in USD. The returned snapshot sets currency="KRW" and cash is also
    computed in KRW to align with the total.

    tot_asst_amt also includes the account's KRW deposit (tot_dncl_amt):
    with 통합증거금 the domestic and overseas sides share one KRW cash
    balance, which snapshot() already records for kis-main. It is taken
    out here so the two snapshots don't count it twice (verified
    2026-10-23: tot_asst_amt 33,712,224 = evlu_amt_smtl_amt 28,141,686 +
    frcr_evlu_tota 4,981,851 + tot_dncl_amt 588,687, the last equal to
    kis-main's cash).
    """
    resp = client.holdings_overseas()
    
    # cost / cost_krw: purchase amount in USD (frcr_pchs_amt) and in KRW at
    # the exchange rates actually paid (pchs_rmnd_wcrc_amt) - their ratio is
    # the average buy rate the tracker splits FX effect from price effect
    # with. Checked live 2026-10-23: frcr_pchs_amt = avg_unpr3 x qty; the
    # KRW figures imply 1,415-1,513 KRW/USD against a current 1,325.5, so
    # they are not today's rate. Not yet matched against the KIS app.
    positions = [
        {"symbol": item["pdno"], "name": item["prdt_name"],
         "qty": int(Decimal(item["ccld_qty_smtl1"])), "price": item["ovrs_now_pric1"],
         "currency": "USD", "cost": item.get("frcr_pchs_amt"),
         "cost_krw": item.get("pchs_rmnd_wcrc_amt")}
        for item in resp.get("output1", [])
        if int(Decimal(item.get("ccld_qty_smtl1", "0"))) > 0
    ]
    
    output3 = resp.get("output3", {})
    # total asset in KRW, minus the KRW deposit kis-main already records
    total = (Decimal(output3.get("tot_asst_amt", "0"))
             - Decimal(output3.get("tot_dncl_amt", "0")))
    
    # Since total is in KRW, cash should also be in KRW to make sense.
    stock_value_krw = Decimal(output3.get("evlu_amt_smtl_amt", "0"))
    cash = total - stock_value_krw

    # USD products (ASSET_ROWS_USD) count as USD cash.
    warnings: tuple[str, ...] = ()
    try:
        rows = _asset_rows(client)
        usd_products = sum((rows[i] for i in ASSET_ROWS_USD), Decimal("0"))
    except Exception as e:  # keep the balance-only snapshot rather than none
        usd_products = Decimal("0")
        warnings = (f"자산현황 조회 실패, 외화 발행어음 빠짐: {e}",)

    return storage.AccountSnapshot(
        account=f"kis-{client.account}-overseas",
        currency="KRW",
        total=total + usd_products,
        cash=cash + usd_products,
        positions=positions,
        warnings=warnings,
    )


def available_cash(client: "KisClient", prices: dict[str, Decimal]) -> Decimal:
    """Cash available for a fresh buy right now (주문가능금액), for resizing
    a buy plan after sells fill - see KisClient.buying_power() for why this
    reads nrcvb_buy_amt and not ord_psbl_cash or snapshot()'s dnca_tot_amt.

    The underlying endpoint wants a symbol/price to query against; any one
    from `prices` works, since nrcvb_buy_amt does not vary with which
    symbol is passed (verified live - see buying_power()'s docstring).
    """
    if not prices:
        raise ValueError(
            "available_cash: prices is empty, no symbol to query "
            "buying power with"
        )
    symbol, price = next(iter(prices.items()))
    resp = client.buying_power(symbol, str(price))
    return Decimal(resp["output"]["nrcvb_buy_amt"])


def batch_price(client: "KisClient", symbols: set[str]) -> dict[str, Decimal]:
    """Last price for each symbol.

    KIS has no multi-symbol quote endpoint, unlike Toss - one price() call
    per symbol. output.stck_prpr was verified live (ISA/102110) earlier in
    this project, not assumed from docs.
    """
    return {sym: Decimal(client.price(sym)["output"]["stck_prpr"])
            for sym in symbols}


def dividend_events(client: "KisClient", symbol: str, *,
                    from_date: date, to_date: date) -> list[dict]:
    """Raw per-event KSD payout history (예탁원정보 배당일정 / HHKDB669102C0)
    between the two dates, confirmed live to cover ETF distributions, not
    just stock dividends.

    Returns [{"record_date": "YYYY-MM-DD", "amount": Decimal}, ...],
    newest-or-oldest order as KIS returns it (callers sort if they need
    to). Zero-amount rows are dropped. Uses per_sto_divi_amt (actual won
    paid per share) - the endpoint's own divi_rate(%) field is not used,
    since face_val comes back "0" for ETFs, so it's unclear what that
    percentage is relative to; a won amount is unambiguous.

    F_DT/T_DT genuinely filter server-side by record_date - verified live
    2026-09-01 by narrowing the range around a known event and watching it
    appear/disappear as expected. Load-bearing for any caller that caches
    this incrementally by date range.

    Does not follow pagination (tr_cont): the shared get()/_request()
    wrapper doesn't expose response headers to check it, and no symbol in
    this universe has come close to a full page of events over a 24-month
    window when this was checked live (2026-09-01: at most 8 rows). If
    that ever changes this will silently undercount rather than raise,
    since it only ever sees the first page.
    """
    resp = client.get(
        "/uapi/domestic-stock/v1/ksdinfo/dividend",
        "HHKDB669102C0",
        params={
            "CTS": "",
            "GB1": "0",
            "F_DT": from_date.strftime("%Y%m%d"),
            "T_DT": to_date.strftime("%Y%m%d"),
            "SHT_CD": symbol,
            "HIGH_GB": "",
        },
    )
    out = []
    for row in resp.get("output1", []):
        amount = Decimal(row.get("per_sto_divi_amt") or "0")
        if amount <= 0:
            continue
        raw = row["record_date"]
        out.append({"record_date": f"{raw[:4]}-{raw[4:6]}-{raw[6:]}",
                    "amount": amount})
    return out


def dividend_schedule(client: "KisClient", symbol: str, *,
                      from_date: date, to_date: date) -> list[dict]:
    """Announced dividend events, kept even before the amount is set.

    Same endpoint as dividend_events(), which drops zero-amount rows since
    it feeds payout history; an upcoming record date is announced first
    and gets its per_sto_divi_amt later (verified live 2026-10-23: future
    record dates come back with "0"; divi_pay_dt is slash-separated, unlike
    record_date). Returns [{"record_date", "amount"
    (Decimal, 0 = not set yet), "pay_date" ("YYYY-MM-DD" or None)}].
    """
    resp = client.get(
        "/uapi/domestic-stock/v1/ksdinfo/dividend",
        "HHKDB669102C0",
        params={
            "CTS": "",
            "GB1": "0",
            "F_DT": from_date.strftime("%Y%m%d"),
            "T_DT": to_date.strftime("%Y%m%d"),
            "SHT_CD": symbol,
            "HIGH_GB": "",
        },
    )

    def iso(raw: str | None) -> str | None:
        # record_date comes as "20260930", divi_pay_dt as "2026/09/30"
        digits = "".join(ch for ch in raw or "" if ch.isdigit())
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}" if len(digits) == 8 else None

    return [{"record_date": iso(row["record_date"]),
             "amount": Decimal(row.get("per_sto_divi_amt") or "0"),
             "pay_date": iso(row.get("divi_pay_dt"))}
            for row in resp.get("output1", [])]


def overseas_realized(client: "KisClient", start: date, end: date) -> list[dict]:
    """Overseas sells with realized P&L between two dates (해외주식 기간손익,
    TTTS3039R), in USD, one row per sell.

    Verified live 2026-10-23 (kis-main):
    - ovrs_rlzt_pfls_amt = frcr_sll_amt_smtl1 - frcr_pchs_amt1 - stck_sll_tlex
      (sell proceeds - average cost - sell-side fee), e.g. ETN 4978.56 -
      4758.2088 - 7.57 = 212.7812.
    - With WCRC_FRCR_DVSN_CD "02" KIS converts BOTH cost and proceeds at
      frst_bltn_exrt (that sell day's first published rate), so its KRW
      figure is not the tax basis, which converts the cost at the buy-date
      rate. Callers get USD plus that rate and decide.
    - At most 20 rows per call; msg_cd KIOK0500 means more follow (KIOK0510:
      complete). Continuing needs the tr_cont request header, which the
      shared get() doesn't send - so a window that comes back incomplete is
      split in half and each half fetched instead.
    """
    resp = client.get(
        "/uapi/overseas-stock/v1/trading/inquire-period-profit",
        "TTTS3039R",
        params={
            "CANO": client.cano, "ACNT_PRDT_CD": client.acnt_prdt_cd,
            "OVRS_EXCG_CD": "", "NATN_CD": "", "CRCY_CD": "", "PDNO": "",
            "INQR_STRT_DT": start.strftime("%Y%m%d"),
            "INQR_END_DT": end.strftime("%Y%m%d"),
            "WCRC_FRCR_DVSN_CD": "01",
            "CTX_AREA_FK200": "", "CTX_AREA_NK200": "",
        },
    )
    if resp.get("msg_cd") == "KIOK0500":
        if start >= end:
            raise RuntimeError(f"more than one page of overseas sells on {start}")
        mid = start + (end - start) / 2
        return (overseas_realized(client, start, mid)
                + overseas_realized(client, mid + timedelta(days=1), end))
    return [{
        "date": f"{r['trad_day'][:4]}-{r['trad_day'][4:6]}-{r['trad_day'][6:]}",
        "symbol": r["ovrs_pdno"], "name": r["ovrs_item_name"],
        "qty": int(Decimal(r["slcl_qty"])),
        "cost": Decimal(r["frcr_pchs_amt1"]),
        "proceeds": Decimal(r["frcr_sll_amt_smtl1"]),
        "fee": Decimal(r["stck_sll_tlex"]),
        "pnl": Decimal(r["ovrs_rlzt_pfls_amt"]),
        "rate": Decimal(r["frst_bltn_exrt"]),
    } for r in resp.get("output1", [])]


def dividend_yield(client: "KisClient", symbol: str, price: Decimal, *,
                   months: int = 12, today: date | None = None) -> Decimal:
    """Trailing distribution yield from real KSD payout history, as a
    fraction of `price`. Thin wrapper over dividend_events() - see there
    for the underlying endpoint/caveats.
    """
    today = today or datetime.now(KST).date()
    events = dividend_events(
        client, symbol,
        from_date=today - timedelta(days=31 * months), to_date=today,
    )
    total = sum((e["amount"] for e in events), Decimal("0"))
    if price <= 0:
        return Decimal("0")
    return total / price


# --- execution interface (see quant/broker.py) ------------------------

def _level(value: str | None) -> Decimal | None:
    """One order-book level, or None when the side is empty.

    KIS fills absent levels with "0" rather than omitting them. Passing a
    zero through as a price would turn "there is no ask" into "the ask is
    zero", which reads downstream as a 100% move away from the last trade
    - the right refusal for the wrong reason, and only by luck.
    """
    if value is None:
        return None
    price = Decimal(value)
    return price if price > 0 else None


def orderbook(client: "KisClient", symbol: str) -> broker.Touch:
    """Best bid/ask. Field names verified live against ISA/102110."""
    out = client.orderbook(symbol).get("output1", {})
    bid, ask = _level(out.get("bidp1")), _level(out.get("askp1"))
    return broker.Touch(
        bid=bid,
        ask=ask,
        bid_volume=int(out.get("bidp_rsqn1") or 0) if bid else 0,
        ask_volume=int(out.get("askp_rsqn1") or 0) if ask else 0,
    )


def place_order(client: "KisClient", order, price: Decimal
                ) -> broker.OrderHandle | None:
    """Send one limit order. None means dry run - nothing was sent."""
    result = client.create_order(
        symbol=order.symbol,
        side=order.side,
        order_type="LIMIT",
        quantity=order.quantity,
        price=str(price),
    )
    if result.get("dryRun"):
        return None

    out = result["output"]
    # Both halves matter: ODNO alone cannot be cancelled later.
    return broker.OrderHandle(order_id=out["ODNO"],
                              org_no=out["KRX_FWDG_ORD_ORGNO"])


def open_orders(client: "KisClient") -> list[broker.OpenOrder]:
    """Our resting orders.

    Verified live on 2026-08-24 against ISA (102110, 1 share, deliberately
    priced 15% below the bid to guarantee it would rest): TTTC8036R's row
    fields are exactly odno / ord_gno_brno / ord_qty / tot_ccld_qty, as
    predicted from this same account's inquire-daily-ccld rows. The
    parse below, the resulting handle, and cancel() were all exercised
    against that real order, which was then cancelled. Keys are still
    read directly rather than with .get() defaults, so a KIS response
    shape change in the future raises instead of quietly reporting an
    order as unfilled.
    """
    rows = client.list_orders().get("output") or []
    return [
        broker.OpenOrder(
            handle=broker.OrderHandle(order_id=row["odno"],
                                      org_no=row["ord_gno_brno"]),
            symbol=row["pdno"],
            quantity=int(row["ord_qty"]),
            filled_quantity=int(row.get("tot_ccld_qty") or 0),
        )
        for row in rows
    ]


def cancel(client: "KisClient", handle: broker.OrderHandle) -> None:
    if handle.org_no is None:
        raise ValueError(
            f"cannot cancel KIS order {handle.order_id}: no org_no on the "
            "handle (KRX_FWDG_ORD_ORGNO is required alongside the id)"
        )
    # quantity=0 selects QTY_ALL_ORD_YN="Y", cancelling whatever remains
    # rather than a figure we would have to re-read to get right.
    client.cancel_order(orgn_odno=handle.order_id, quantity=0,
                        branch_id=handle.org_no)


def order_status(client: "KisClient", handle: broker.OrderHandle
                 ) -> broker.OrderStatus | None:
    """One order's quantities from today's order inquiry.

    Verified against live TTTC8001R rows (kis-isa, 2026-08-31, 10-01,
    10-19) on 2026-11-01. A cancel does not show on the original order's
    row: once confirmed, the original reads rmn_qty 0 with only its fill
    in tot_ccld_qty, and its cncl_cfrm_qty stays 0. The cancelled
    quantity is the ord_qty of a separate cancel row (sll_buy_dvsn_cd_name
    '매수취소*'/'매도취소*') whose orgn_odno is the original's odno. The
    ODNO-filtered query returns both rows.

    The order is open while rmn_qty > 0, even with a cancel row already
    present (accepted, not yet confirmed). It is closed once nothing
    remains and every share is accounted for as filled, cancelled (cancel
    rows plus cncl_cfrm_qty) or rejected. Rows that do not add up, lack a
    field, or have a child row that is not a cancel (we never amend an
    order) return None. An order we cannot account for must stop the run,
    not be guessed at.

    commission and tax stay None: KIS's order inquiry does not return
    per-order fees, and a rate-based estimate would be recorded as though
    it were the broker's own figure.
    """
    today = datetime.now(KST).strftime("%Y%m%d")
    rows = client.daily_orders(today, today,
                               odno=handle.order_id).get("output1") or []
    match = next((r for r in rows if r.get("odno") == handle.order_id), None)
    if match is None:
        return None
    children = [r for r in rows if r.get("orgn_odno") == handle.order_id]
    if any("취소" not in r.get("sll_buy_dvsn_cd_name", "") for r in children):
        log.warning("KIS order %s: a child row is not a cancel: %s",
                    handle.order_id, children)
        return None

    try:
        ordered = int(match["ord_qty"])
        filled = int(match["tot_ccld_qty"])
        remaining = int(match["rmn_qty"])
        closed = (int(match["cncl_cfrm_qty"]) + int(match["rjct_qty"])
                  + sum(int(r["ord_qty"]) for r in children))
        average = match["avg_prvs"]
    except (KeyError, ValueError) as e:
        log.warning("KIS order %s: unreadable row (%s): %s",
                    handle.order_id, e, match)
        return None

    if remaining > 0:
        adds_up = filled + remaining <= ordered
    else:
        adds_up = filled + closed == ordered
    if not adds_up:
        log.warning("KIS order %s: quantities do not add up "
                    "(filled %d + cancelled/rejected %d + remaining %d "
                    "vs ordered %d)", handle.order_id, filled, closed,
                    remaining, ordered)
        return None

    return broker.OrderStatus(
        quantity=ordered,
        filled_quantity=filled,
        open=remaining > 0,
        execution={
            "filledQuantity": str(filled),
            "averageFilledPrice": average,
            "commission": None,
            "tax": None,
        },
    )

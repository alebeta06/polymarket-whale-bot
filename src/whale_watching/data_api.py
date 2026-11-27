"""
Polymarket Data API Client
Fetches whale data from Polymarket's public Data API
"""
import aiohttp
import asyncio
from typing import List, Dict, Optional, Tuple
from loguru import logger as log

# data-api v2 /trades snake_case keys -> v1 camelCase names used by wallet_forensics
V2_TRADE_KEYS = {
    "proxy_wallet": "proxyWallet",
    "token_id": "asset",
    "condition_id": "conditionId",
    "event_slug": "eventSlug",
    "outcome_index": "outcomeIndex",
    "transaction_hash": "transactionHash",
}


class PolymarketDataAPI:
    """Client for Polymarket public APIs (data-api.* and lb-api.*)."""

    BASE_URL = "https://data-api.polymarket.com"
    LEADERBOARD_BASE_URL = "https://lb-api.polymarket.com"

    def __init__(self):
        self.session: Optional[aiohttp.ClientSession] = None

    async def _ensure_session(self):
        """Ensure aiohttp session exists"""
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()

    async def close(self):
        """Close the HTTP session"""
        if self.session and not self.session.closed:
            await self.session.close()

    async def get_leaderboard(self, window: str = "all", limit: int = 100) -> List[Dict]:
        """Fetch top traders by realized profit.

        Endpoint: GET https://lb-api.polymarket.com/profit?window=<W>&limit=N
        Each row: {proxyWallet, amount (PnL in USD), pseudonym, name, ...}

        Args:
            window: 'all', '30d' (~month), or '1d' (~day). Other values 400.
            limit: Max number of rows.
        """
        await self._ensure_session()

        url = f"{self.LEADERBOARD_BASE_URL}/profit"
        params = {"window": window, "limit": limit}

        try:
            async with self.session.get(url, params=params) as response:
                if response.status == 200:
                    data = await response.json()
                    if not isinstance(data, list):
                        log.warning(f"Leaderboard payload not a list: {type(data).__name__}")
                        return []
                    log.info(f"Fetched {len(data)} users from leaderboard (window={window})")
                    return data
                else:
                    body = (await response.text())[:200]
                    log.error(f"Leaderboard API error {response.status}: {body}")
                    return []
        except Exception as e:
            log.error(f"Error fetching leaderboard: {e}")
            return []
    
    async def get_user_portfolio(self, address: str) -> Optional[Dict]:
        """
        Get portfolio information for a specific user
        
        Args:
            address: Wallet address
        
        Returns:
            Portfolio data or None if error
        """
        await self._ensure_session()
        
        url = f"{self.BASE_URL}/users/{address}/portfolio"
        
        try:
            async with self.session.get(url) as response:
                if response.status == 200:
                    data = await response.json()
                    return data
                else:
                    log.warning(f"Portfolio API error for {address}: {response.status}")
                    return None
        except Exception as e:
            log.error(f"Error fetching portfolio for {address}: {e}")
            return None
    
    async def get_user_trades(
        self,
        address: str,
        limit: int = 100,
        after_timestamp: Optional[float] = None,
    ) -> List[Dict]:
        """
        Get recent trades for a specific user.

        Endpoint: GET https://data-api.polymarket.com/trades?user=<address>&limit=N
        Each trade dict contains: proxyWallet, side, asset, conditionId, size, price,
        timestamp (unix seconds), title, slug, outcome, outcomeIndex, transactionHash, ...

        Args:
            address: Wallet address (lowercase 0x-prefixed)
            limit: Max number of trades to fetch from the API
            after_timestamp: If set, only trades with timestamp strictly greater than this
                are returned (client-side filter; the public endpoint has no `since` param).

        Returns:
            List of trade dictionaries, newest first.
        """
        await self._ensure_session()

        url = f"{self.BASE_URL}/trades"
        params = {"user": address, "limit": limit}

        try:
            async with self.session.get(url, params=params) as response:
                if response.status == 200:
                    data = await response.json()
                    if not isinstance(data, list):
                        log.warning(f"Unexpected trades payload type for {address[:10]}...: {type(data).__name__}")
                        return []
                    if after_timestamp is not None:
                        data = [t for t in data if float(t.get("timestamp", 0)) > after_timestamp]
                    return data
                else:
                    log.warning(f"Trades API error for {address}: {response.status}")
                    return []
        except Exception as e:
            log.error(f"Error fetching trades for {address}: {e}")
            return []
    
    async def get_user_trades_page(
        self,
        address: str,
        limit: int = 500,
        cursor: Optional[str] = None,
        taker_only: bool = False,
        retries: int = 4,
    ) -> Optional[Tuple[List[Dict], Optional[str]]]:
        """One page of /v2/trades with cursor pagination and explicit takerOnly.

        `takerOnly` defaults to TRUE on the server side (verified: omitting it
        returns the same rows as takerOnly=true). For a maker strategy that default
        hides most of the wallet's fills, so callers analysing behaviour must pass
        False.

        Pass `cursor=None` for the first page, then the `next_cursor` returned by
        the previous call. `offset` is not accepted by v2 (HTTP 400).

        Returns `(rows, next_cursor)`: rows may be empty (end of history) and
        next_cursor is None when there are no more pages. Returns None on a hard
        error, so the caller can stop paginating.
        """
        # v1 /trades returns 410 since data-api v2: path is /v2/trades, pagination is
        # cursor-only (offset -> 400), rows come wrapped in {"data", "pagination"} with
        # snake_case keys. Keys are mapped back to v1 names so callers stay unchanged.
        await self._ensure_session()
        url = f"{self.BASE_URL}/v2/trades"
        params = {
            "user": address,
            "limit": limit,
            "takerOnly": "true" if taker_only else "false",
        }
        if cursor:
            params["cursor"] = cursor
        offset = cursor or "start"  # for log messages only
        delay = 1.0
        for attempt in range(retries):
            try:
                async with self.session.get(url, params=params) as response:
                    if response.status == 200:
                        data = await response.json()
                        rows = data.get("data") if isinstance(data, dict) else None
                        if not isinstance(rows, list):
                            return None
                        rows = [{V2_TRADE_KEYS.get(k, k): v for k, v in r.items()} for r in rows]
                        pag = data.get("pagination") or {}
                        nxt = pag.get("next_cursor") if pag.get("has_more") else None
                        return rows, nxt
                    if response.status == 429 or response.status >= 500:
                        log.warning(f"/trades {response.status} at offset={offset}, retry in {delay:.0f}s")
                        await asyncio.sleep(delay)
                        delay *= 2
                        continue
                    body = (await response.text())[:200]
                    log.warning(f"/trades {response.status} at offset={offset}: {body}")
                    return None
            except Exception as e:
                log.warning(f"/trades error at offset={offset}: {e}; retry in {delay:.0f}s")
                await asyncio.sleep(delay)
                delay *= 2
        return None

    async def resolve_username(self, username: str) -> Optional[str]:
        """Best-effort username -> proxyWallet via gamma public-search.

        The endpoint shape is not formally documented as stable; if this returns
        None, copy the 0x address from the profile page and pass it directly.
        """
        await self._ensure_session()
        url = "https://gamma-api.polymarket.com/public-search"
        params = {"q": username, "search_profiles": "true"}
        try:
            async with self.session.get(url, params=params) as response:
                if response.status != 200:
                    return None
                data = await response.json()
        except Exception as e:
            log.warning(f"public-search error: {e}")
            return None
        target = username.lstrip("@").lower()
        for p in (data or {}).get("profiles") or []:
            names = {str(p.get(k) or "").lower() for k in ("name", "pseudonym", "username")}
            if target in names and p.get("proxyWallet"):
                return str(p["proxyWallet"]).lower()
        return None

    async def get_user_stats(self, address: str) -> Optional[Dict]:
        """
        Get statistics for a specific user
        
        Args:
            address: Wallet address
        
        Returns:
            User stats or None if error
        """
        await self._ensure_session()
        
        url = f"{self.BASE_URL}/users/{address}/stats"
        
        try:
            async with self.session.get(url) as response:
                if response.status == 200:
                    data = await response.json()
                    return data
                else:
                    log.warning(f"Stats API error for {address}: {response.status}")
                    return None
        except Exception as e:
            log.error(f"Error fetching stats for {address}: {e}")
            return None


# Example usage
async def main():
    api = PolymarketDataAPI()
    
    # Fetch top 50 traders
    leaderboard = await api.get_leaderboard(period="all", limit=50)
    print(f"Found {len(leaderboard)} top traders")
    
    if leaderboard:
        # Get details of top trader
        top_trader = leaderboard[0]
        address = top_trader.get('address')
        
        stats = await api.get_user_stats(address)
        print(f"Top trader stats: {stats}")
    
    await api.close()


if __name__ == "__main__":
    asyncio.run(main())

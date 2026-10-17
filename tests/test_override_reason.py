from __future__ import annotations

import unittest

from app.candidate_policy import short_exclusion_reason


class ShortExclusionReasonTests(unittest.TestCase):
    def test_strips_boilerplate(self) -> None:
        self.assertEqual(short_exclusion_reason("WEB-DL / WEBDL 不在电影策略范围"), "WEB-DL")
        self.assertEqual(short_exclusion_reason("WEBRip 不在电影策略范围"), "WEBRip")
        self.assertEqual(short_exclusion_reason("制作组未识别"), "制作组未识别")
        self.assertEqual(short_exclusion_reason(None), "不符合入馆标准")


class PoolRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_retire_search_clients_drops_the_shared_pools(self) -> None:
        from app.clients import _pool

        _pool._search_clients.clear()
        client = _pool._search_client(5, None)
        self.assertIs(_pool._search_client(5, None), client)
        self.assertEqual(_pool.retire_search_clients("test"), 1)
        self.assertIsNot(_pool._search_client(5, None), client)  # 重建了新的池
        await _pool.close_search_clients()
        await client.aclose()
        _pool._retired.discard(client)

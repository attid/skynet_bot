import pytest

from other.stellar.constants import MTLAddresses, MTLAssets
from other.stellar.dividend_commands import _get_mtl_balances


def _credit_balance(asset_code: str, amount: str, issuer: str = MTLAddresses.public_issuer) -> dict:
    return {
        "asset_type": "credit_alphanum4" if len(asset_code) <= 4 else "credit_alphanum12",
        "asset_code": asset_code,
        "asset_issuer": issuer,
        "balance": amount,
    }


def _pool_balance(pool_id: str, shares: str) -> dict:
    return {
        "asset_type": "liquidity_pool_shares",
        "liquidity_pool_id": pool_id,
        "balance": shares,
    }


def _pool(pool_id: str, total_shares: str, reserves: dict[str, str]) -> dict:
    return {
        "id": pool_id,
        "total_shares": total_shares,
        "reserves_dict": reserves,
    }


def test_get_mtl_balances_includes_direct_and_pool_balances():
    mtl_key = f"{MTLAssets.mtl_asset.code}:{MTLAssets.mtl_asset.issuer}"
    rect_key = f"{MTLAssets.mtlrect_asset.code}:{MTLAssets.mtlrect_asset.issuer}"
    account = {
        "balances": [
            _credit_balance("MTL", "10"),
            _credit_balance("MTLRECT", "5"),
            _credit_balance("EURMTL", "100"),
            _pool_balance("mtl-pool", "25"),
            _pool_balance("rect-pool", "10"),
            _pool_balance("combined-pool", "50"),
        ]
    }
    pools = {
        "mtl-pool": _pool("mtl-pool", "100", {mtl_key: "400", "native": "1000"}),
        "rect-pool": _pool("rect-pool", "200", {rect_key: "100", "native": "500"}),
        "combined-pool": _pool("combined-pool", "200", {mtl_key: "80", rect_key: "40"}),
    }

    balance_mtl, balance_rect = _get_mtl_balances(account, pools)

    assert balance_mtl == pytest.approx(130)
    assert balance_rect == pytest.approx(20)


def test_get_mtl_balances_ignores_foreign_missing_and_invalid_pool_balances():
    account = {
        "balances": [
            _credit_balance("MTL", "7"),
            _credit_balance("MTL", "100", issuer="GFOREIGNISSUER"),
            _credit_balance("MTLRECT", "100", issuer="GFOREIGNISSUER"),
            _pool_balance("missing-pool", "10"),
            _pool_balance("empty-pool", "10"),
            _pool_balance("zero-share-pool", "0"),
            _pool_balance("unrelated-pool", "5"),
        ]
    }
    pools = {
        "empty-pool": _pool("empty-pool", "0", {}),
        "zero-share-pool": _pool("zero-share-pool", "10", {}),
        "unrelated-pool": _pool("unrelated-pool", "10", {"EURMTL:issuer": "1000"}),
    }

    assert _get_mtl_balances(account, pools) == (7, 0)

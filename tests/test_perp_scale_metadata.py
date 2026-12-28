from __future__ import annotations

import gzip
import linecache
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest
from scalecodec.base import ScaleBytes

from _public_test_keys import PUBLIC_TEST_PRIVATE_KEY
from deepx_sdk import ChainClient, _native_py, _perp_market
from deepx_sdk._perp_market import _perp_cancel_params, _perp_place_params
from deepx_sdk._vendor_substrate import SubstrateInterface


SUBACCOUNT = "0x" + "22" * 20
SIZE = 10_000_000
TP = 55_000_000
SL = 45_000_000


@pytest.fixture(scope="module", params=["testnet-380", "devnet-230"])
def runtime(request):
    source = Path(__file__).with_name("fixtures") / f"{request.param}.scale.gz"
    substrate = SubstrateInterface(url="http://localhost", auto_discover=False)
    substrate.metadata = substrate.runtime_config.create_scale_object("MetadataVersioned")
    substrate.metadata.decode(ScaleBytes("0x" + gzip.decompress(source.read_bytes()).hex()))
    substrate.runtime_config.add_portable_registry(substrate.metadata)
    substrate.block_hash = "0x" + "11" * 32
    yield request.param == "devnet-230", substrate
    substrate.close()


@pytest.mark.parametrize("take_profit,stop_loss", [(None, None), (TP, None), (None, SL), (TP, SL)])
@pytest.mark.parametrize("replace", [False, True], ids=["place", "replace"])
def test_attached_tp_sl_round_trips_real_scale_metadata(
    runtime, monkeypatch, take_profit, stop_loss, replace,
):
    upgraded, substrate = runtime
    monkeypatch.setattr(substrate, "init_runtime", lambda **_: None)
    monkeypatch.setattr(substrate, "rpc_request", lambda *_: pytest.fail("Unexpected RPC request"))

    def query(module, storage, params, *, block_hash):
        assert upgraded and replace
        assert (module, storage, params, block_hash) == (
            "PerpMarket", "ConditionalOrders", [SUBACCOUNT, 111], substrate.block_hash,
        )
        return SimpleNamespace(value={"kind": "Parent", "fills": {"size": 5_000_000}})

    monkeypatch.setattr(substrate, "query", query)
    place = _perp_place_params(
        subaccount=SUBACCOUNT, market_id=1, is_long=True, size=SIZE, price=50_000_000,
        order_type=0, slippage=None, take_profit=take_profit, stop_loss=stop_loss,
        reduce_only=False, post_only=0, cloid=None,
    )
    if replace:
        cancel = _perp_cancel_params(
            subaccount=SUBACCOUNT, market_id=1, order_id=111, fast_cancel=False,
        )["params"]
        call = substrate.compose_call("Subaccount", "modify_orders", {
            "ops": [{"Cancel": {"Perp": cancel}}, {"Place": {"Perp": place}}],
        })
    else:
        call = substrate.compose_call("PerpMarket", "place_order", {"params": place})

    decoder = substrate.runtime_config.create_scale_object(
        "Call", data=ScaleBytes(call.data.to_hex()), metadata=substrate.metadata,
    )
    decoded = decoder.decode()
    assert decoded["call_function"] == ("modify_orders" if replace else "place_order")
    args = {arg["name"]: arg["value"] for arg in decoded["call_args"]}
    params = args["ops"][1]["Place"]["Perp"] if replace else args["params"]
    size = SIZE + 5_000_000 if upgraded and replace else SIZE
    assert params["size"] == size
    assert params["stp_mode"] == "None"
    for field, condition, price in (
        ("take_profit", "TakeProfit", take_profit), ("stop_loss", "StopLoss", stop_loss),
    ):
        expected = price
        if upgraded and price is not None:
            expected = {
                "condition": condition,
                "source": "Mark",
                "trigger_price": price,
                "quantity": {"Partial": size},
                "execution": {"Market": None},
            }
        assert params[field] == expected


@pytest.mark.parametrize("quantity,extra_fill,encoded_size,aggregate", [
    pytest.param({"new_total_quantity": 8}, 0, 5, 8, id="control"),
    pytest.param({"new_total_quantity": 8}, 2, 5, 10, id="intervening-fill"),
    pytest.param({"new_total_quantity": 10}, 2, 7, 12, id="price-only"),
    pytest.param({"size": 2}, 2, 2, 7, id="size-below-filled"),
])
def test_ordinary_amend_signed_quantity(
    runtime, monkeypatch, quantity, extra_fill, encoded_size, aggregate,
):
    upgraded, substrate = runtime
    monkeypatch.setattr(substrate, "init_runtime", lambda **_: None)
    monkeypatch.setattr(substrate, "runtime_version", 230 if upgraded else 380)
    monkeypatch.setattr(substrate, "transaction_version", 1)
    monkeypatch.setattr(substrate, "get_block_hash", lambda _: substrate.block_hash)
    monkeypatch.setattr(substrate, "rpc_request", lambda *_: pytest.fail("Unexpected RPC request"))
    monkeypatch.setattr(substrate, "query", lambda *args, **kwargs: SimpleNamespace(value=None))
    monkeypatch.setattr(_native_py, "_create_substrate", lambda *args, **kwargs: substrate)

    old = SimpleNamespace(size_filled=3)

    def order_info(**kwargs):
        assert "new_total_quantity" in quantity, "size must not read fills"
        return old

    def submit(node, extrinsic, **kwargs):
        # Simulate fills on the original order after the replacement is signed.
        old.size_filled += extra_fill
        decoded = node.runtime_config.create_scale_object(
            "Extrinsic", data=ScaleBytes(extrinsic.data.to_hex()), metadata=extrinsic.metadata,
        ).decode()
        args = {arg["name"]: arg["value"] for arg in decoded["call"]["call_args"]}
        place = args["ops"][1]["Place"]["Perp"]
        assert place["price"] == 101
        assert place["size"] == encoded_size
        assert old.size_filled + place["size"] == aggregate
        return SimpleNamespace(is_success=True, triggered_events=[{
            "module_id": "Subaccount", "event_id": "BatchOps",
            "attributes": {"op_results": [
                [0, {"Ok": {"Perp": {"OrderCancelled": {"order_id": 111}}}}],
                [1, {"Ok": {"Perp": {"OrderPlaced": {"order_id": 222}}}}],
            ]},
        }])

    monkeypatch.setattr(_perp_market, "order_info", order_info)
    monkeypatch.setattr(_native_py, "_submit_extrinsic_with_timeout", submit)
    client = ChainClient(
        substrate_ws="wss://unused.invalid", evm_rpc_url="https://unused.invalid",
        private_key=PUBLIC_TEST_PRIVATE_KEY, subaccount=SUBACCOUNT,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = client.perp_market.modify_order(
            order_id=111, market_id=1, is_long=True, price=101, nonce_ms=123, **quantity,
        )

    assert result.order_id == 222
    notices = [w for w in caught if "new_total_quantity" in str(w.message)]
    if "new_total_quantity" in quantity:
        (notice,) = notices
        assert notice.category is DeprecationWarning
        assert notice.filename == __file__
        assert "client.perp_market.modify_order(" in linecache.getline(__file__, notice.lineno)
        assert "exceed" in str(notice.message) and "size" in str(notice.message)
    else:
        assert not notices


def test_attached_parent_encodes_requested_total(runtime, monkeypatch):
    upgraded, substrate = runtime
    monkeypatch.setattr(substrate, "init_runtime", lambda **_: None)
    monkeypatch.setattr(substrate, "rpc_request", lambda *_: pytest.fail("Unexpected RPC request"))

    def query(module, storage, params, *, block_hash):
        assert upgraded and (module, storage) == ("PerpMarket", "ConditionalOrders")
        return SimpleNamespace(value={"kind": "Parent", "fills": {"size": 4}})

    monkeypatch.setattr(substrate, "query", query)
    # With 3 filled at the initial read, the precomputed size is 5. The
    # attached parent must still encode 8 even if a fourth unit has filled.
    place = _perp_place_params(
        subaccount=SUBACCOUNT, market_id=1, is_long=True, size=5, price=50_000_000,
        order_type=0, slippage=None, take_profit=TP, stop_loss=None,
        reduce_only=False, post_only=0, cloid=None,
    )
    cancel = _perp_cancel_params(subaccount=SUBACCOUNT, market_id=1, order_id=111, fast_cancel=False)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        call = substrate.compose_call("Subaccount", "modify_orders", {
            "ops": [{"Cancel": {"Perp": cancel["params"]}}, {"Place": {"Perp": place}}],
            "_perp_total_quantity": 8,
        })

    decoder = substrate.runtime_config.create_scale_object(
        "Call", data=ScaleBytes(call.data.to_hex()), metadata=substrate.metadata,
    )
    args = {arg["name"]: arg["value"] for arg in decoder.decode()["call_args"]}
    replacement = args["ops"][1]["Place"]["Perp"]
    assert replacement["size"] == (8 if upgraded else 5)
    if upgraded:
        assert replacement["take_profit"]["quantity"] == {"Partial": 8}
    assert len([w for w in caught if "new_total_quantity" in str(w.message)]) == (0 if upgraded else 1)

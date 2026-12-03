#!/usr/bin/env python3
"""Demonstrate IntentExecutionAdapter loading and redemption/finality dispatch from repo root."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "test") not in sys.path:
    sys.path.insert(0, str(ROOT / "test"))

from conftest import load_contract, reset  # noqa: E402
from ExecutionAdapter import ExecutionAdapterError, IntentExecutionAdapter  # noqa: E402

PRINCIPAL = "0x38409cca5f5ca70f3fe189638a87862318b478dd"
OPERATOR = "0x1111111111111111111111111111111111111111"
EXECUTOR = "0x2222222222222222222222222222222222222222"
TARGET = "uniswap-v3-router.eth"
METHOD = "exactInputSingle"
PAYLOAD = json.dumps(
    {"tokenIn": "USDC", "tokenOut": "WETH", "amount": 2500, "maxSlippageBps": 25},
    separators=(",", ":"),
)
VALID_INTENT = json.dumps(
    {"method": METHOD, "target": TARGET, "payload": PAYLOAD},
    separators=(",", ":"),
)


class _ExecutorGuardClient:
    """Executor-bound client calling IntentMandateGuard methods."""

    def __init__(self, contract):
        self._contract = contract

    def get_ticket(self, ticket_id: int):
        return self._contract.get_ticket(ticket_id)

    def redeem_ticket(self, ticket_id: int, intent_json: str):
        gl = sys.modules["genlayer"]
        gl.message.sender_address = gl.Address(EXECUTOR)
        return self._contract.redeem_ticket(ticket_id, intent_json)


def main() -> int:
    mod = load_contract(ROOT)
    gl = sys.modules["genlayer"]
    reset(gl)

    guard = mod.IntentMandateGuard()
    gl.message.sender_address = gl.Address(PRINCIPAL)
    mandate_id = guard.register_mandate(
        gl.Address(OPERATOR),
        gl.Address(EXECUTOR),
        json.dumps([
            "Maximum slippage tolerance must not exceed 50 bps.",
            "Only USDC to WETH swaps on approved routers are permitted.",
        ]),
        json.dumps(["exactInputSingle", "multicall"]),
        50000,
        10,
        3600,
    )

    gl.message.sender_address = gl.Address(OPERATOR)
    unfinalized_ticket_id = guard.issue_ticket(mandate_id, 1, VALID_INTENT, 2500, 600)
    finalized_ticket_id = guard.issue_ticket(mandate_id, 2, VALID_INTENT, 2500, 600)

    finality_state = {"finalized": False}
    blocked_calls = []
    adapter = IntentExecutionAdapter(
        _ExecutorGuardClient(guard),
        chain_id=61997,
        contract_address=str(gl.message.contract_address.as_hex),
        wait_for_finality=lambda _tid: finality_state["finalized"],
    )

    unfinalized_blocked = False
    try:
        adapter.consume_and_execute(
            unfinalized_ticket_id,
            TARGET,
            METHOD,
            PAYLOAD,
            action_handler=lambda *args: blocked_calls.append(args),
        )
    except ExecutionAdapterError:
        unfinalized_blocked = True

    finality_state["finalized"] = True
    record = adapter.consume_and_execute(
        finalized_ticket_id,
        TARGET,
        METHOD,
        PAYLOAD,
        action_handler=lambda t, m, cd: {
            "dispatched": True,
            "target": t,
            "method": m,
            "calldata_bytes": len(cd.encode("utf-8")),
        },
    )

    print(
        json.dumps(
            {
                "adapter_module": IntentExecutionAdapter.__module__,
                "unfinalized_blocked": unfinalized_blocked,
                "blocked_external_calls": len(blocked_calls),
                "ticket_id": record["ticket_id"],
                "mandate_id": record["mandate_id"],
                "state_after": record["state_after"],
                "proof_verified": record["proof_verified"],
                "calldata_sha256": record["calldata_sha256"],
                "external_effect": record["external_effect"],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

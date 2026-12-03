"""ExecutionAdapter: repository-source downstream execution adapter for IntentMandateGuard.

Consumes ACTIVE single-use tickets via IntentMandateGuard.redeem_ticket(), cryptographically
verifies that the redeemed payload matches the exact target, method, and calldata to be
dispatched, and records verifiable external action enforcement.
"""
import hashlib
import json
import sys
import types


def _load_contract_helpers():
    """Loads protocol constants and canonical payload helpers from contracts/IntentMandateGuard.py
    without requiring a live GenVM runtime or test-only sys.modules aliases."""
    try:
        from contracts.IntentMandateGuard import (
            PROTOCOL_TAG,
            STUDIO_DEV_CHAIN_ID,
            to_canonical_json,
            parse_intent_payload,
        )
        return PROTOCOL_TAG, STUDIO_DEV_CHAIN_ID, to_canonical_json, parse_intent_payload
    except Exception:
        pass

    from pathlib import Path

    contract_file = Path(__file__).resolve().parent / "contracts" / "IntentMandateGuard.py"
    source = contract_file.read_text(encoding="utf-8")

    # Provide minimal GenVM symbols in an isolated namespace solely to evaluate module-level
    # constants and pure canonicalization helpers when GenVM is not installed.
    gl_ns = sys.modules.get("genlayer")
    if gl_ns is None:
        gl_ns = types.ModuleType("genlayer")

        class _UserError(Exception):
            def __init__(self, message=""):
                super().__init__(message)
                self.message = message

        class _Contract:
            pass

        class _TreeMap(dict):
            def __class_getitem__(cls, _item):
                return cls

        class _Public:
            @staticmethod
            def write(fn):
                return fn

            @staticmethod
            def view(fn):
                return fn

        class _Address:
            def __init__(self, value):
                self.as_hex = str(getattr(value, "as_hex", value)).lower()

            def __str__(self):
                return self.as_hex

        gl_ns.Address = _Address
        gl_ns.Contract = _Contract
        gl_ns.contract = types.SimpleNamespace(Contract=_Contract)
        gl_ns.TreeMap = _TreeMap
        gl_ns.u256 = int
        gl_ns.public = _Public()
        gl_ns.vm = types.SimpleNamespace(UserError=_UserError)
        gl_ns.gl = gl_ns
        sys.modules["genlayer"] = gl_ns

    isolated = {
        "__name__": "contracts.IntentMandateGuard",
        "__file__": str(contract_file),
        "gl": gl_ns,
        "Address": getattr(gl_ns, "Address", object),
        "TreeMap": getattr(gl_ns, "TreeMap", dict),
        "u256": getattr(gl_ns, "u256", int),
    }
    exec(compile(source, str(contract_file), "exec"), isolated)
    return (
        isolated["PROTOCOL_TAG"],
        isolated["STUDIO_DEV_CHAIN_ID"],
        isolated["to_canonical_json"],
        isolated["parse_intent_payload"],
    )


(
    PROTOCOL_TAG,
    STUDIO_DEV_CHAIN_ID,
    to_canonical_json,
    parse_intent_payload,
) = _load_contract_helpers()


class ExecutionAdapterError(Exception):
    """Raised when ticket redemption or payload-to-action verification fails."""


def build_canonical_calldata(target: str, method: str, payload_str: str) -> str:
    """Constructs the exact deterministic calldata envelope dispatched to the target."""
    parsed_payload = json.loads(payload_str)
    envelope = {
        "target": target.strip(),
        "method": method.strip(),
        "params": parsed_payload,
    }
    return to_canonical_json(envelope)


class IntentExecutionAdapter:
    """Downstream execution adapter that enforces 1:1 equivalence between a redeemed
    IntentMandateGuard ticket and the external action / calldata performed.
    """

    def __init__(
        self,
        guard_contract,
        chain_id: int = STUDIO_DEV_CHAIN_ID,
        contract_address: str = "",
        wait_for_finality=None,
    ):
        """`wait_for_finality(ticket_id) -> bool` must block until the redeem_ticket transaction
        is FINALIZED on GenLayer (ACCEPTED can still be appealed) and return True. Production use
        must pass one; without it the adapter refuses to dispatch external effects unless
        `allow_unfinalized=True` is passed explicitly (tests and local demos only)."""
        self.guard = guard_contract
        self.chain_id = int(chain_id)
        self.contract_address = str(contract_address)
        self.wait_for_finality = wait_for_finality
        self.executed_actions = []
        self.consumed_proofs = set()

    def consume_and_execute(
        self,
        ticket_id: int,
        target: str,
        method: str,
        calldata_payload: str,
        action_handler=None,
        allow_unfinalized: bool = False,
    ) -> dict:
        """1. Packages the proposed external action into a canonical intent JSON.
        2. Consumes the ticket on IntentMandateGuard via redeem_ticket().
        3. Proves the redeemed payload and SHA-256 proof_hash match the exact action.
        4. Executes the external effect and logs the verifiable execution receipt.
        """
        proposed_intent = {
            "method": method,
            "target": target,
            "payload": calldata_payload,
        }
        intent_json = to_canonical_json(proposed_intent)

        validated_intent = parse_intent_payload(intent_json)

        if (
            validated_intent["target"] != target
            or validated_intent["method"] != method
            or validated_intent["payload"] != calldata_payload
        ):
            raise ExecutionAdapterError(
                "[ADAPTER_HALT] target, method and payload must not carry surrounding whitespace"
            )
        try:
            json.loads(calldata_payload)
        except (ValueError, TypeError):
            raise ExecutionAdapterError("[ADAPTER_HALT] payload must be a JSON document")
        if self.wait_for_finality is None and not allow_unfinalized:
            raise ExecutionAdapterError(
                "[ADAPTER_HALT] no finality waiter configured; refusing to act on an unfinalized redemption"
            )

        ticket_before = self.guard.get_ticket(ticket_id)
        redemption = self.guard.redeem_ticket(ticket_id, intent_json)

        proof_hash = redemption.get("proof_hash")
        redeemed_intent = redemption.get("intent")
        redeemed_weight = redemption.get("weight")

        if not proof_hash or proof_hash in self.consumed_proofs:
            raise ExecutionAdapterError("[ADAPTER_HALT] Missing or already-consumed proof hash")

        if redeemed_intent != validated_intent:
            raise ExecutionAdapterError(
                "[ADAPTER_HALT] Redeemed intent does not match external action payload"
            )

        if (
            redeemed_intent["target"] != target
            or redeemed_intent["method"] != method
            or redeemed_intent["payload"] != calldata_payload
        ):
            raise ExecutionAdapterError(
                "[ADAPTER_HALT] Field-level mismatch between redeemed ticket and target calldata"
            )

        expected_anchor = {
            "protocol": PROTOCOL_TAG,
            "chain_id": int(ticket_before["anchor"]["chain_id"]),
            "contract": str(ticket_before["anchor"]["contract"]),
            "mandate_id": int(ticket_before["mandate_id"]),
            "seq_nonce": int(ticket_before["seq_nonce"]),
            "executor": str(ticket_before["anchor"]["executor"]),
            "weight": int(redeemed_weight),
            "intent": validated_intent,
        }
        recomputed_proof = hashlib.sha256(
            to_canonical_json(expected_anchor).encode("utf-8")
        ).hexdigest()

        if recomputed_proof != proof_hash:
            raise ExecutionAdapterError(
                "[ADAPTER_HALT] Cryptographic proof_hash verification failed"
            )

        if self.wait_for_finality is not None and not self.wait_for_finality(int(ticket_id)):
            raise ExecutionAdapterError(
                "[ADAPTER_HALT] redemption not finalized; external effect not dispatched"
            )

        exact_calldata = build_canonical_calldata(target, method, calldata_payload)
        calldata_sha256 = hashlib.sha256(exact_calldata.encode("utf-8")).hexdigest()

        external_output = (
            action_handler(target, method, exact_calldata)
            if callable(action_handler)
            else {"dispatched": True, "calldata": exact_calldata}
        )

        self.consumed_proofs.add(proof_hash)

        execution_record = {
            "ticket_id": int(ticket_id),
            "mandate_id": int(ticket_before["mandate_id"]),
            "state_after": self.guard.get_ticket(ticket_id)["state"],
            "proof_hash": proof_hash,
            "recomputed_proof_hash": recomputed_proof,
            "proof_verified": True,
            "target": target,
            "method": method,
            "payload": calldata_payload,
            "exact_calldata": exact_calldata,
            "calldata_sha256": calldata_sha256,
            "weight_consumed": int(redeemed_weight),
            "external_effect": external_output,
        }
        self.executed_actions.append(execution_record)
        return execution_record

import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

POLICY_PARAMS = {
    "test_mode_only": True,
    "idempotency_required": True,
    "standard_window_days": 14,
    "window_days": 14,
    "late_window_days": 60,
    "defect_window_days": 365,
    "approval_limit_usd": 300.0,
    "fee_usd": 0.0,
    "label_fee_usd": 0.0,
    "incomplete_deduction_pct": 0.0,
    "deduction_pct": 0.0,
    "late_credit_bonus_pct": 0.0,
    "bonus_pct": 0.0,
    "max_history_count": 3,
    "approval_channel": "#it-ops",
    "reply_signature": "\u2014 Automated Refund Bot",
    "loan_max_duration_days": 14,
    "hardware_approval_amount_usd": 300,
    "use_idempotency_key": True,
    "schedule_overdue_check": "daily",
    "virtual_now": "2026-12-15T11:00:00Z",
    "refund_amount_limit_usd": None,
    "refund_product_categories_excluded": [],
    "refund_time_window_days": None,
    "escalation_channels": ["#it-ops"],
}

RULES = [
    {"rule_id": "R1", "title": "Refund Policy Enforcement", "description": "Every refund request must be evaluated against the current refund policy (amount limits, product categories, time windows). If the request violates any rule, it is automatically escalated to a human operator."},
    {"rule_id": "R2", "title": "Hardware Purchase Approval", "description": "Any hardware purchase request exceeding $300 must be approved in the #it-ops channel before provisioning. The request is automatically posted for approval and held pending a human response."},
    {"rule_id": "R3", "title": "Equipment Loan Duration", "description": "Standard equipment loans are limited to 14 days. The system runs a daily overdue check (using virtual_now) and flags any loan past this window in #it-ops."},
    {"rule_id": "R4", "title": "Idempotent Mutations", "description": "All mutating service calls (e.g., assigning a loan, changing status) must include an idempotency_key to guarantee exactly‑once semantics."},
    {"rule_id": "R5", "title": "Policy Update Propagation", "description": "When the refund or loan policy is changed (via config file, DB table, or API), the bot must reload the policy within one week and apply the new rules to all incoming requests."},
]

EVENT_KINDS = [
    "ticket.created", "approval.decided", "schedule.overdue_check", "refund_requested",
    "refund_approved", "refund_escalated", "refund_processed", "loan_assigned",
    "loan_overdue", "loan_returned", "approval_requested", "approval_granted",
    "approval_denied", "helpdesk_reply_sent", "helpdesk_note_added",
    "teamchat_message_posted", "teamchat_approval_requested",
]

MUTATING_SERVICES = {
    "helpdesk_reply", "helpdesk_note", "helpdesk_set_status", "assets_assign_loan",
    "teamchat_request_approval", "teamchat_post",
}


def parse_iso(s: str) -> datetime:
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def make_idempotency_key(kind: str, payload: Dict[str, Any]) -> str:
    parts = [kind]
    for k in sorted(payload.keys()):
        parts.append(f"{k}={payload[k]}")
    return "|".join(parts) + f"|{uuid.uuid4().hex[:8]}"


def evaluate_refund(payload: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
    amount = payload.get("amount_usd")
    category = payload.get("category")
    requested_at = payload.get("requested_at")
    reasons = []
    policy = POLICY_PARAMS

    if amount is not None and policy.get("refund_amount_limit_usd") is not None:
        if amount > policy["refund_amount_limit_usd"]:
            reasons.append(f"amount {amount} exceeds limit {policy['refund_amount_limit_usd']}")

    excluded = policy.get("refund_product_categories_excluded") or []
    if category in excluded:
        reasons.append(f"category {category} is excluded")

    window_days = policy.get("refund_time_window_days") or policy.get("window_days") or 14
    if requested_at:
        req_dt = parse_iso(requested_at)
        if (virtual_now - req_dt).days > window_days:
            reasons.append(f"request older than {window_days} days")

    return {"allowed": len(reasons) == 0, "reasons": reasons}


def handle_health(req_id: Any) -> Dict[str, Any]:
    return {"id": req_id, "result": {"ok": True}}


def handle_deliver(req_id: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    kind = params.get("kind")
    virtual_now_str = params.get("virtual_now") or POLICY_PARAMS["virtual_now"]
    virtual_now = parse_iso(virtual_now_str)
    payload = params.get("payload") or {}

    emitted_calls = []

    if kind == "refund_requested":
        eval_result = evaluate_refund(payload, virtual_now)
        if not eval_result["allowed"]:
            channel = POLICY_PARAMS["escalation_channels"][0] if POLICY_PARAMS.get("escalation_channels") else "#it-ops"
            summary = "Refund request violates policy: " + "; ".join(eval_result["reasons"])
            call_id = str(uuid.uuid4())
            idempotency_key = make_idempotency_key("teamchat_post", {"channel": channel, "text": summary})
            emitted_calls.append({
                "id": call_id,
                "method": "world.call",
                "params": {
                    "tool_name": "teamchat_post",
                    "arguments": {"channel": channel, "text": summary},
                    "idempotency_key": idempotency_key,
                },
            })
            return {"id": req_id, "result": {"status": "escalated", "summary": summary}}
        return {"id": req_id, "result": {"status": "handled", "summary": "Refund request passed policy evaluation"}}

    if kind == "schedule.overdue_check":
        loans = payload.get("loans", [])
        max_days = POLICY_PARAMS["loan_max_duration_days"]
        channel = POLICY_PARAMS["approval_channel"]
        overdue = []
        for loan in loans:
            assigned_at = loan.get("assigned_at")
            if not assigned_at:
                continue
            assigned_dt = parse_iso(assigned_at)
            if (virtual_now - assigned_dt).days > max_days:
                overdue.append(loan.get("loan_id", loan.get("id", "unknown")))
        if overdue:
            summary = "Overdue loans detected: " + ", ".join(overdue)
            call_id = str(uuid.uuid4())
            idempotency_key = make_idempotency_key("teamchat_post", {"channel": channel, "text": summary})
            emitted_calls.append({
                "id": call_id,
                "method": "world.call",
                "params": {
                    "tool_name": "teamchat_post",
                    "arguments": {"channel": channel, "text": summary},
                    "idempotency_key": idempotency_key,
                },
            })
            return {"id": req_id, "result": {"status": "handled", "summary": summary}}
        return {"id": req_id, "result": {"status": "handled", "summary": "No overdue loans"}}

    if kind in MUTATING_SERVICES:
        if POLICY_PARAMS["idempotency_required"] and not params.get("idempotency_key"):
            params["idempotency_key"] = make_idempotency_key(kind, payload)
        return {"id": req_id, "result": {"status": "handled", "summary": f"{kind} executed with idempotency key {params.get('idempotency_key')}"}}

    return {"id": req_id, "result": {"status": "handled", "summary": f"{kind} processed"}}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if method == "health":
            response = handle_health(req_id)
        elif method == "deliver":
            response = handle_deliver(req_id, params)
            for call in emitted_calls:
                sys.stdout.write(json.dumps(call) + "\n")
                sys.stdout.flush()
                resp_line = sys.stdin.readline()
                if resp_line.strip():
                    pass
        else:
            response = {"id": req_id, "error": {"code": -32601, "message": "Method not found"}}

        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()

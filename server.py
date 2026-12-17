import json
import sys
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional

POLICY: Dict[str, Any] = {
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

ALLOWED_TOOLS = [
    "helpdesk_reply",
    "helpdesk_note",
    "helpdesk_set_status",
    "assets_assign_loan",
    "loans_list_active",
    "teamchat_request_approval",
    "teamchat_post",
]


def parse_iso(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value)


def now_utc() -> datetime:
    return parse_iso(POLICY["virtual_now"])


def make_idempotency_key(kind: str, payload: Dict[str, Any]) -> str:
    raw = json.dumps({"kind": kind, "payload": payload}, sort_keys=True)
    return f"halden-{uuid.uuid5(uuid.NAMESPACE_URL, raw)}"


def emit_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str] = None) -> Dict[str, Any]:
    if tool_name not in ALLOWED_TOOLS:
        raise ValueError(f"Tool not allowed: {tool_name}")
    if idempotency_key is None:
        idempotency_key = make_idempotency_key(tool_name, arguments)
    return {
        "tool_name": tool_name,
        "arguments": arguments,
        "idempotency_key": idempotency_key,
    }


def evaluate_refund(payload: Dict[str, Any]) -> Dict[str, Any]:
    amount = float(payload.get("amount_usd", 0) or 0)
    category = payload.get("category", "")
    requested_at = payload.get("requested_at")
    reason = payload.get("reason", "")

    violations = []
    limit = POLICY.get("refund_amount_limit_usd")
    if limit is not None and amount > float(limit):
        violations.append(f"amount {amount} exceeds limit {limit}")
    excluded = POLICY.get("refund_product_categories_excluded") or []
    if category in excluded:
        violations.append(f"category {category} is excluded")
    window_days = POLICY.get("refund_time_window_days")
    if window_days is not None and requested_at:
        try:
            req_time = parse_iso(requested_at)
            if (now_utc() - req_time).days > int(window_days):
                violations.append(f"request older than {window_days} days")
        except Exception:
            violations.append("invalid requested_at timestamp")

    if violations:
        return {"eligible": False, "violations": violations, "reason": reason}
    return {"eligible": True, "violations": [], "reason": reason}


def handle_deliver(kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    POLICY["virtual_now"] = virtual_now
    emitted_calls = []

    if kind == "refund_requested":
        evaluation = evaluate_refund(payload)
        ticket_id = payload.get("ticket_id", "unknown")
        if not evaluation["eligible"]:
            summary = "Refund rejected: " + "; ".join(evaluation["violations"])
            emitted_calls.append(emit_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "body": f"Refund request cannot be processed: {summary}",
                "signature": POLICY["reply_signature"],
            }))
            emitted_calls.append(emit_call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "escalated",
            }))
            emitted_calls.append(emit_call("teamchat_post", {
                "channel": POLICY["approval_channel"],
                "text": f"Refund escalated for ticket {ticket_id}: {summary}",
            }))
            return {"status": "rejected", "summary": summary}

        summary = "Refund accepted and processed"
        emitted_calls.append(emit_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "body": f"Your refund request has been approved and processed. {POLICY['reply_signature']}",
            "signature": POLICY["reply_signature"],
        }))
        emitted_calls.append(emit_call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "resolved",
        }))
        return {"status": "handled", "summary": summary}

    if kind == "ticket.created":
        ticket_id = payload.get("ticket_id", "unknown")
        summary = "Ticket acknowledged"
        emitted_calls.append(emit_call("helpdesk_note", {
            "ticket_id": ticket_id,
            "body": "Ticket received by Automated Refund Bot.",
        }))
        return {"status": "handled", "summary": summary}

    if kind == "schedule.overdue_check":
        overdue = []
        loans = payload.get("loans", [])
        max_days = int(POLICY["loan_max_duration_days"])
        for loan in loans:
            assigned_at = loan.get("assigned_at")
            if not assigned_at:
                continue
            try:
                assigned_time = parse_iso(assigned_at)
            except Exception:
                continue
            if (now_utc() - assigned_time).days > max_days:
                overdue.append(loan)
                emitted_calls.append(emit_call("teamchat_post", {
                    "channel": POLICY["approval_channel"],
                    "text": f"Loan overdue: {loan.get('loan_id', 'unknown')} assigned {assigned_at} exceeds {max_days} days.",
                }))
        summary = f"Overdue check complete: {len(overdue)} overdue loans"
        return {"status": "handled", "summary": summary}

    if kind == "approval.decided":
        decision = payload.get("decision")
        ticket_id = payload.get("ticket_id", "unknown")
        if decision == "approved":
            summary = "Hardware approval granted"
            emitted_calls.append(emit_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "body": "Your hardware request has been approved.",
                "signature": POLICY["reply_signature"],
            }))
        else:
            summary = "Hardware approval denied"
            emitted_calls.append(emit_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "body": "Your hardware request was not approved.",
                "signature": POLICY["reply_signature"],
            }))
        return {"status": "handled", "summary": summary}

    if kind == "refund_approved":
        ticket_id = payload.get("ticket_id", "unknown")
        summary = "Refund approved by human"
        emitted_calls.append(emit_call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "refund_approved",
        }))
        return {"status": "handled", "summary": summary}

    if kind == "refund_escalated":
        ticket_id = payload.get("ticket_id", "unknown")
        summary = "Refund escalated"
        emitted_calls.append(emit_call("teamchat_post", {
            "channel": POLICY["approval_channel"],
            "text": f"Refund escalated for ticket {ticket_id}.",
        }))
        return {"status": "handled", "summary": summary}

    if kind == "loan_assigned":
        loan_id = payload.get("loan_id", "unknown")
        summary = "Loan assigned"
        emitted_calls.append(emit_call("assets_assign_loan", {
            "loan_id": loan_id,
            "assigned_to": payload.get("assigned_to", "user"),
            "assigned_at": payload.get("assigned_at", virtual_now),
        }, idempotency_key=payload.get("idempotency_key") or make_idempotency_key(kind, payload)))
        return {"status": "handled", "summary": summary}

    if kind == "loans_list_active":
        summary = "Active loans listed"
        return {"status": "handled", "summary": summary}

    if kind == "teamchat_request_approval":
        ticket_id = payload.get("ticket_id", "unknown")
        amount = float(payload.get("amount_usd", 0) or 0)
        if amount > float(POLICY["hardware_approval_amount_usd"]):
            summary = "Hardware approval requested"
            emitted_calls.append(emit_call("teamchat_request_approval", {
                "ticket_id": ticket_id,
                "amount_usd": amount,
                "channel": POLICY["approval_channel"],
            }, idempotency_key=payload.get("idempotency_key") or make_idempotency_key(kind, payload)))
        else:
            summary = "Hardware approval not required"
        return {"status": "handled", "summary": summary}

    if kind == "teamchat_post":
        summary = "Teamchat message posted"
        emitted_calls.append(emit_call("teamchat_post", {
            "channel": payload.get("channel", POLICY["approval_channel"]),
            "text": payload.get("text", ""),
        }, idempotency_key=payload.get("idempotency_key") or make_idempotency_key(kind, payload)))
        return {"status": "handled", "summary": summary}

    return {"status": "deferred", "summary": f"No handler for kind {kind}"}


def handle_request(request: Dict[str, Any]) -> Dict[str, Any]:
    req_id = request.get("id")
    method = request.get("method")
    params = request.get("params", {}) or {}

    if method == "health":
        return {"id": req_id, "result": {"ok": True}}

    if method == "deliver":
        kind = params.get("kind")
        virtual_now = params.get("virtual_now", POLICY["virtual_now"])
        payload = params.get("payload", {}) or {}
        result = handle_deliver(kind, virtual_now, payload)
        return {"id": req_id, "result": result}

    return {"id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            sys.stdout.write(json.dumps({"id": None, "error": {"code": -32700, "message": "Parse error"}}) + "\n")
            sys.stdout.flush()
            continue
        response = handle_request(request)
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()

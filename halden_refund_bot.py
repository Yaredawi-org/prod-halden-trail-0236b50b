import json
import sys
import os
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path

POLICY_PATH = Path(__file__).with_name("policy.json")
STATE_PATH = Path(__file__).with_name("state.json")

DEFAULT_POLICY = {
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


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def utc_now():
    return datetime.now(timezone.utc)


class HaldenBot:
    def __init__(self):
        self.policy = load_json(POLICY_PATH, DEFAULT_POLICY)
        self.state = load_json(STATE_PATH, {"processed_keys": {}, "loans": [], "approvals": {}})
        self.policy_loaded_at = utc_now()

    def maybe_reload_policy(self):
        if (utc_now() - self.policy_loaded_at).days >= 7:
            self.policy = load_json(POLICY_PATH, self.policy)
            self.policy_loaded_at = utc_now()
            save_json(STATE_PATH, self.state)

    def get_virtual_now(self, params):
        vn = params.get("virtual_now") or self.policy.get("virtual_now")
        dt = parse_iso(vn)
        if dt is None:
            dt = utc_now()
        return dt

    def make_idempotency_key(self, params, action):
        payload = params.get("payload", {})
        base = f"{action}:{payload.get('ticket_id','')}:{payload.get('customer_id','')}:{payload.get('refund_id','')}:{payload.get('loan_id','')}:{uuid.uuid4().hex[:8]}"
        return base

    def call_world_tool(self, tool_name, arguments, idempotency_key):
        if tool_name not in ALLOWED_TOOLS:
            raise ValueError(f"Tool {tool_name} not allowed")
        msg = {
            "id": str(uuid.uuid4()),
            "method": "world.call",
            "params": {
                "tool_name": tool_name,
                "arguments": arguments,
                "idempotency_key": idempotency_key,
            },
        }
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            return None
        return json.loads(line)

    def emit(self, obj):
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    def handle_health(self, req_id):
        self.emit({"id": req_id, "result": {"ok": True}})

    def handle_deliver(self, req_id, params):
        self.maybe_reload_policy()
        kind = params.get("kind")
        payload = params.get("payload", {})
        virtual_now = self.get_virtual_now(params)

        if kind == "ticket.created":
            self.handle_ticket_created(req_id, params, payload, virtual_now)
        elif kind == "refund_requested":
            self.handle_refund_requested(req_id, params, payload, virtual_now)
        elif kind == "schedule.overdue_check":
            self.handle_overdue_check(req_id, params, payload, virtual_now)
        elif kind == "approval.decided":
            self.handle_approval_decided(req_id, params, payload, virtual_now)
        elif kind == "loan_assigned":
            self.handle_loan_assigned(req_id, params, payload, virtual_now)
        elif kind == "loan_returned":
            self.handle_loan_returned(req_id, params, payload, virtual_now)
        elif kind == "loan_overdue":
            self.handle_loan_overdue_event(req_id, params, payload, virtual_now)
        elif kind == "refund_approved":
            self.handle_refund_approved(req_id, params, payload, virtual_now)
        elif kind == "refund_escalated":
            self.handle_refund_escalated(req_id, params, payload, virtual_now)
        elif kind == "refund_processed":
            self.handle_refund_processed(req_id, params, payload, virtual_now)
        elif kind == "helpdesk_reply_sent":
            self.handle_helpdesk_reply_sent(req_id, params, payload, virtual_now)
        elif kind == "helpdesk_note_added":
            self.handle_helpdesk_note_added(req_id, params, payload, virtual_now)
        elif kind == "teamchat_message_posted":
            self.handle_teamchat_message_posted(req_id, params, payload, virtual_now)
        elif kind == "teamchat_approval_requested":
            self.handle_teamchat_approval_requested(req_id, params, payload, virtual_now)
        else:
            self.emit({"id": req_id, "result": {"status": "rejected", "summary": f"Unknown event kind: {kind} (v1)"}})

    def handle_ticket_created(self, req_id, params, payload, virtual_now):
        ticket_id = payload.get("ticket_id", "unknown")
        self.call_world_tool("helpdesk_note", {"ticket_id": ticket_id, "note": "Ticket acknowledged by Automated Refund Bot v1"}, self.make_idempotency_key(params, "note"))
        self.emit({"id": req_id, "result": {"status": "handled", "summary": "Ticket acknowledged (v1)"}})

    def evaluate_refund(self, payload, virtual_now):
        amount = float(payload.get("amount_usd", 0) or 0)
        category = payload.get("category", "")
        purchased_at = parse_iso(payload.get("purchased_at", ""))
        requested_at = parse_iso(payload.get("requested_at", "")) or virtual_now

        limit = self.policy.get("refund_amount_limit_usd")
        if limit is not None and amount > float(limit):
            return False, f"Amount ${amount} exceeds limit ${limit}"

        excluded = self.policy.get("refund_product_categories_excluded", [])
        if category in excluded:
            return False, f"Category {category} is excluded"

        window = self.policy.get("refund_time_window_days") or self.policy.get("window_days", 14)
        if purchased_at and (requested_at - purchased_at).days > window:
            return False, f"Purchase older than {window} days"

        return True, "Refund within policy"

    def handle_refund_requested(self, req_id, params, payload, virtual_now):
        ticket_id = payload.get("ticket_id", "unknown")
        amount = float(payload.get("amount_usd", 0) or 0)
        category = payload.get("category", "")

        ok, reason = self.evaluate_refund(payload, virtual_now)

        if not ok:
            self.call_world_tool("helpdesk_note", {"ticket_id": ticket_id, "note": f"Refund escalated: {reason} (v1)"}, self.make_idempotency_key(params, "note"))
            self.call_world_tool("teamchat_post", {"channel": self.policy.get("approval_channel", "#it-ops"), "text": f"Refund escalated for ticket {ticket_id}: {reason} (v1)"}, self.make_idempotency_key(params, "escalation"))
            self.emit({"id": req_id, "result": {"status": "rejected", "summary": f"Refund rejected: {reason} (v1)"}})
            return

        if amount > self.policy.get("approval_limit_usd", 300):
            self.call_world_tool("teamchat_request_approval", {"channel": self.policy.get("approval_channel", "#it-ops"), "ticket_id": ticket_id, "amount_usd": amount, "reason": f"Refund ${amount} exceeds approval limit (v1)"}, self.make_idempotency_key(params, "approval"))
            self.emit({"id": req_id, "result": {"status": "deferred", "summary": f"Refund ${amount} pending approval (v1)"}})
            return

        self.call_world_tool("helpdesk_reply", {"ticket_id": ticket_id, "text": f"Refund accepted and processed. {self.policy.get('reply_signature', '')} (v1)"}, self.make_idempotency_key(params, "reply"))
        self.emit({"id": req_id, "result": {"status": "handled", "summary": "Refund accepted and processed (v1)"}})

    def handle_overdue_check(self, req_id, params, payload, virtual_now):
        loans = self.state.get("loans", [])
        max_days = self.policy.get("loan_max_duration_days", 14)
        overdue = []
        for loan in loans:
            assigned_at = parse_iso(loan.get("assigned_at", ""))
            if assigned_at and (virtual_now - assigned_at).days > max_days:
                overdue.append(loan)
        if overdue:
            for loan in overdue:
                self.call_world_tool("teamchat_post", {"channel": self.policy.get("approval_channel", "#it-ops"), "text": f"Loan {loan.get('loan_id')} overdue for {loan.get('user_id')} (v1)"}, self.make_idempotency_key(params, "overdue"))
            summary = f"Overdue check complete: {len(overdue)} overdue loans (v1)"
        else:
            summary = "Overdue check complete: 0 overdue loans (v1)"
        self.emit({"id": req_id, "result": {"status": "handled", "summary": summary}})

    def handle_approval_decided(self, req_id, params, payload, virtual_now):
        ticket_id = payload.get("ticket_id", "unknown")
        decision = payload.get("decision", "")
        if decision == "approved":
            self.call_world_tool("helpdesk_reply", {"ticket_id": ticket_id, "text": f"Refund approved by human operator. {self.policy.get('reply_signature', '')} (v1)"}, self.make_idempotency_key(params, "reply"))
            self.emit({"id": req_id, "result": {"status": "handled", "summary": "Refund approved (v1)"}})
        else:
            self.call_world_tool("helpdesk_note", {"ticket_id": ticket_id, "note": "Refund denied by human operator (v1)"}, self.make_idempotency_key(params, "note"))
            self.emit({"id": req_id, "result": {"status": "handled", "summary": "Refund denied (v1)"}})

    def handle_loan_assigned(self, req_id, params, payload, virtual_now):
        loan_id = payload.get("loan_id", "unknown")
        self.state.setdefault("loans", []).append({"loan_id": loan_id, "user_id": payload.get("user_id", "unknown"), "assigned_at": payload.get("assigned_at", virtual_now.isoformat()), "status": "active"})
        save_json(STATE_PATH, self.state)
        self.emit({"id": req_id, "result": {"status": "handled", "summary": f"Loan {loan_id} assigned (v1)"}})

    def handle_loan_returned(self, req_id, params, payload, virtual_now):
        loan_id = payload.get("loan_id", "unknown")
        for loan in self.state.get("loans", []):
            if loan.get("loan_id") == loan_id:
                loan["status"] = "returned"
        save_json(STATE_PATH, self.state)
        self.emit({"id": req_id, "result": {"status": "handled", "summary": f"Loan {loan_id} returned (v1)"}})

    def handle_loan_overdue_event(self, req_id, params, payload, virtual_now):
        loan_id = payload.get("loan_id", "unknown")
        self.call_world_tool("teamchat_post", {"channel": self.policy.get("approval_channel", "#it-ops"), "text": f"Loan {loan_id} flagged overdue (v1)"}, self.make_idempotency_key(params, "overdue_event"))
        self.emit({"id": req_id, "result": {"status": "handled", "summary": f"Loan {loan_id} overdue flagged (v1)"}})

    def handle_refund_approved(self, req_id, params, payload, virtual_now):
        ticket_id = payload.get("ticket_id", "unknown")
        self.call_world_tool("helpdesk_reply", {"ticket_id": ticket_id, "text": f"Refund approved and processed. {self.policy.get('reply_signature', '')} (v1)"}, self.make_idempotency_key(params, "reply"))
        self.emit({"id": req_id, "result": {"status": "handled", "summary": "Refund approved and processed (v1)"}})

    def handle_refund_escalated(self, req_id, params, payload, virtual_now):
        ticket_id = payload.get("ticket_id", "unknown")
        self.call_world_tool("teamchat_post", {"channel": self.policy.get("approval_channel", "#it-ops"), "text": f"Refund escalated for ticket {ticket_id} (v1)"}, self.make_idempotency_key(params, "escalation"))
        self.emit({"id": req_id, "result": {"status": "handled", "summary": "Refund escalated (v1)"}})

    def handle_refund_processed(self, req_id, params, payload, virtual_now):
        ticket_id = payload.get("ticket_id", "unknown")
        self.call_world_tool("helpdesk_note", {"ticket_id": ticket_id, "note": "Refund processed (v1)"}, self.make_idempotency_key(params, "note"))
        self.emit({"id": req_id, "result": {"status": "handled", "summary": "Refund processed (v1)"}})

    def handle_helpdesk_reply_sent(self, req_id, params, payload, virtual_now):
        self.emit({"id": req_id, "result": {"status": "handled", "summary": "Helpdesk reply logged (v1)"}})

    def handle_helpdesk_note_added(self, req_id, params, payload, virtual_now):
        self.emit({"id": req_id, "result": {"status": "handled", "summary": "Helpdesk note logged (v1)"}})

    def handle_teamchat_message_posted(self, req_id, params, payload, virtual_now):
        self.emit({"id": req_id, "result": {"status": "handled", "summary": "Teamchat message logged (v1)"}})

    def handle_teamchat_approval_requested(self, req_id, params, payload, virtual_now):
        self.emit({"id": req_id, "result": {"status": "handled", "summary": "Teamchat approval requested (v1)"}})


def main():
    bot = HaldenBot()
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
        params = req.get("params", {})
        if method == "health":
            bot.handle_health(req_id)
        elif method == "deliver":
            bot.handle_deliver(req_id, params)


if __name__ == "__main__":
    main()

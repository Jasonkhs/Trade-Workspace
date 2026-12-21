"""Fail-closed kill switch. This module blocks new orders; it does not auto-liquidate."""
class KillSwitch:
    def __init__(self):
        self.active = False
        self.reason = ""

    def trigger(self, reason="manual"):
        self.active, self.reason = True, str(reason)

    def reset(self, explicit_operator_confirmation=False):
        if not explicit_operator_confirmation:
            raise PermissionError("Explicit operator confirmation required")
        self.active, self.reason = False, ""

    def allow_new_orders(self):
        return not self.active

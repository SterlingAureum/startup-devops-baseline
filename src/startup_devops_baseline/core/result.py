"""Outcomes for readable but incomplete or conflicting delivery facts."""


class Stop(Exception):
    def __init__(self, reason, decision="unknown"):
        self.reason = reason
        self.decision = decision
        super().__init__(reason)


def require(condition, reason, decision="unknown"):
    if not condition:
        raise Stop(reason, decision)


def reject_if(condition, reason):
    require(not condition, reason, "blocked")

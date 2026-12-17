from datetime import timedelta

from grelmicro import Grelmicro
from grelmicro.coordination import Lock
from grelmicro.health import HealthChecks

cart = Lock("cart")
checkout = Lock("checkout", lease_duration=30)

micro = Grelmicro(uses=[HealthChecks(timeout=2)])

report = micro.describe_config()
print(report.render())

lease = report.of(cart)["lease_duration"]
assert lease.value == timedelta(seconds=120)
assert lease.source == "env"
assert lease.variable == "GREL_LOCK_CART_LEASE_DURATION"

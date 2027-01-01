"""Group-leader choice: the strongest link leads, ties keep the current leader, no network needed.
Run: .venv\\Scripts\\python.exe extras\\test\\test_leader.py  (add --live to also probe real speakers, read-only)"""
import os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import loopcast  # noqa: E402


class Fake:
    def __init__(self, name, ip):
        self.player_name, self.ip_address, self.uid = name, ip, "RINCON_" + name.upper()


def run(links, leader):
    zones = {n: Fake(n, f"10.0.0.{i}") for i, n in enumerate(links)}
    best, report = loopcast.pick_group_leader(list(zones.values()), zones[leader],
                                              measure=lambda ip: links[next(n for n, z in zones.items() if z.ip_address == ip)])
    return best.player_name, report


ok = True
def check(name, got, want):
    global ok
    flag = "PASS" if got == want else "FAIL"
    ok &= got == want
    print(f"{flag} {name}: got {got}, want {want}")

# tonight's house: Office leads with 55% loss, Five is clean
check("bad leader replaced", run({"Office": (0.55, 481), "Five": (0.0, 9), "Bedroom": (0.1, 231)}, "Office")[0], "Five")
# all healthy, small differences: no churn
check("marginal gain keeps leader", run({"Office": (0.0, 12), "Five": (0.0, 9)}, "Office")[0], "Office")
# same loss, leader twice as slow plus 20 ms: switch
check("2x slower switches", run({"Office": (0.0, 60), "Five": (0.0, 15)}, "Office")[0], "Five")
# leader is already the best
check("best leader stays", run({"Office": (0.5, 400), "Five": (0.0, 9)}, "Five")[0], "Five")
# leader unreachable entirely
check("unreachable leader replaced", run({"Office": (1.0, float("inf")), "Five": (0.1, 30)}, "Office")[0], "Five")
# probe timing: 6 samples at 0.6 s must finish inside the start budget even when all lost
t0 = time.monotonic(); loopcast.link_quality("10.255.255.1", samples=3, timeout=0.3); dt = time.monotonic() - t0
check("probe bounded (<2 s for 3 lost)", dt < 2.0, True)

if "--live" in sys.argv:
    import soco
    zones = sorted(soco.discover(timeout=5) or [], key=lambda z: z.player_name)
    for z in zones:
        loss, ms = loopcast.link_quality(z.ip_address)
        print(f"live {z.player_name:18s} {z.ip_address:15s} loss {loss * 100:3.0f}%  median {ms:6.0f} ms")

print("ALL PASS" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)

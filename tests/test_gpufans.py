"""gpufans.py: GPU fans on an ESP32 for the fan tiers (fake sender, no network)."""
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))

import config   # noqa: E402
import gpufans  # noqa: E402


def test_sends_min_ttl_and_failsafe_then_drops_the_link_after_three_failures():
    config.save({"gpu_fans_host": "esp-gpu.local", "gpu_fans_min_pct": 25, "gpu_fans_failsafe_pct": 100,
                 "gpu_fans_ttl_sec": 5})
    calls, down = [], {"v": False}

    def sender(host, pct, ttl, fs, temp=None):
        if down["v"]:
            raise OSError("no route")
        calls.append((host, pct, ttl, fs))
        return {"pct": pct}

    g = gpufans.GpuFans(sender)
    threading.Thread(target=g.run, daemon=True).start()
    g.request(10, None, 70.0)
    r = g.results.get(timeout=3)
    assert r["ok"] and r["pct"] == 10
    assert calls[-1] == ("esp-gpu.local", [25, 25, 25], 5, 100)   # never below the minimum
    assert g.link_ok() and g.snapshot()["sent_pct"] == 10
    down["v"] = True
    for _ in range(3):
        g.request(80)
        time.sleep(1.2)
    assert not g.link_ok() and "no route" in g.snapshot()["error"]
    while not g.results.empty():
        assert not g.results.get_nowait()["ok"]                 # each failed change is reported
    down["v"] = False
    g.request(80)
    assert g.results.get(timeout=3)["ok"] and g.link_ok()


def test_not_configured_means_no_tiers():
    assert not gpufans.GpuFans().configured({"gpu_fans_host": " "})
    assert gpufans.GpuFans().configured({"gpu_fans_host": "10.0.0.9"})


def test_card_map():
    m = gpufans.card_map({"gpu_fans_cards": "0000:88:00.0=1, 0000:B1:00.0=2; bad, 0000:01:00.0=9"})
    assert m == {"0000:88:00.0": 0, "0000:b1:00.0": 1}
    assert gpufans.card_map({"gpu_fans_cards": ""}) == {}


def test_send_carries_per_fan_speeds_and_the_highest_for_old_firmware(monkeypatch):
    seen = {}

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"pct": 70}'

    def fake_open(req, timeout):
        seen["url"], seen["token"] = req.full_url, req.headers.get("X-token")
        return Resp()

    monkeypatch.setattr(gpufans.urllib.request, "urlopen", fake_open)
    monkeypatch.setattr(gpufans, "TOKEN", "t0k")
    assert gpufans.send("esp", [40, 70, 25], 15, 100, 81.24) == {"pct": 70}
    assert "pct=70" in seen["url"] and "pcts=40%2C70%2C25" in seen["url"] and "t=81.2" in seen["url"]
    assert seen["token"] == "t0k"
    gpufans.send("esp", 55, 15, 100)
    assert "pct=55" in seen["url"] and "pcts" not in seen["url"]


def test_each_card_follows_its_own_curve():
    import loop
    s = {**config.load(), "thresholds": [[60, 20], [70, 40], [78, 60], [84, 80], [90, 100], [96, 100]],
         "gpu_fans_min_pct": 25, "predict_sec": 0, "hold_sec": 30, "step_down_sec": 10, "step_down_pct": 10}
    cmap = {"0000:88:00.0": 0, "0000:b1:00.0": 1}
    gpus = [{"card": "card1", "pci": "0000:88:00.0", "fan_curve_c": 88.0, "memory_c": 60.0},
            {"card": "card2", "pci": "0000:b1:00.0", "fan_curve_c": 65.0, "memory_c": 55.0}]
    pc = loop.PerCardFans()
    pcts, per = pc.decide(gpus, cmap, 95, 0, {**s, "mem_offset_c": None})
    assert pcts[0] == 95 and pcts[1] == 30 and pcts[2] == 95     # own curves; ch3 unmapped -> hottest
    assert [p["pct"] for p in per] == [95, 30]
    pc.commit(cmap, pcts)
    gpus[0]["fan_curve_c"] = 70.0                                  # card1 cools: holds, then steps down
    assert pc.decide(gpus, cmap, 40, 5, {**s, "mem_offset_c": None})[0][0] == 95
    assert pc.decide(gpus, cmap, 40, 36, {**s, "mem_offset_c": None})[0][0] == 85
    gpus[1] = {**gpus[1], "fan_curve_c": None, "memory_c": None}  # card2's sensor gone -> hottest card's speed
    assert pc.decide(gpus, cmap, 40, 37, {**s, "mem_offset_c": None})[0][1] == 40
    assert pc.decide(gpus, cmap, 60, 38, {**s, "mem_offset_c": None}, failsafe=True)[0] == [60, 60, 60]

"""Locust load generator and three experimental workload shapes.

Select scenario via environment variable SCENARIO:
  - ramp  : 15-minute gradual ramp (10 -> 200 -> 10 users)
  - burst : 5x flash burst (20 -> 100 users in 5 seconds)
  - noisy : Steady active web traffic paired with stress-ng in Container 3

Set LOAD_PROFILE=heavy for upper-limit saturation stress, or FAST_SMOKE=1 for ~90s check.
"""

import os
from locust import HttpUser, LoadTestShape, between, task


class WebApiUser(HttpUser):
    wait_time = (
        between(0.12, 0.25)
        if os.getenv("LOAD_PROFILE", "standard").strip().lower() == "heavy"
        else between(0.35, 0.65)
    )

    @task
    def hit_work(self) -> None:
        with self.client.get("/work", name="/work", catch_response=True) as resp:
            if resp.status_code != 200:
                resp.failure(f"HTTP {resp.status_code}")


class ExperimentLoadShape(LoadTestShape):
    """Deterministic time-varying user shape matching Section V-B scenarios."""

    def __init__(self) -> None:
        super().__init__()
        self.scenario = os.getenv("SCENARIO", "ramp").strip().lower()
        self.smoke = os.getenv("FAST_SMOKE", "0") == "1"
        self.heavy = os.getenv("LOAD_PROFILE", "standard").strip().lower() == "heavy"

    def tick(self) -> tuple[int, float] | None:
        t = self.get_run_time()

        if self.scenario == "ramp":
            if self.heavy:
                # Heavy upper-limit ramp (100s): 20 -> 240 -> 20 tight-wait users
                total = 100.0
                half = total / 2.0
                if t > total:
                    return None
                if t <= half:
                    users = int(round(20 + (220 * (t / half))))
                else:
                    users = int(round(240 - (220 * ((t - half) / half))))
                return max(20, users), 16.0

            # Full: 15 min (900s): 0..450s (10 -> 200), 450..900s (200 -> 10)
            total = 90.0 if self.smoke else 900.0
            half = total / 2.0
            if t > total:
                return None
            if t <= half:
                users = int(round(10 + (190 * (t / half))))
            else:
                users = int(round(200 - (190 * ((t - half) / half))))
            return max(10, users), 5.0

        if self.scenario == "burst":
            if self.heavy:
                # 8x upper-limit flash burst (95s): 25 -> 200 users in 5s -> hold 45s -> recover 25s
                if t > 95.0:
                    return None
                if t < 20.0:
                    return 25, 15.0
                if t < 70.0:
                    return 200, 36.0
                return 25, 36.0

            # 5x flash burst: 20 -> 100 users in 5 seconds
            if self.smoke:
                # 0..20s: 20 | 20..25s: jump to 100 | 25..65s: hold 100 | 65..85s: 20
                if t > 85.0:
                    return None
                if t < 20.0:
                    return 20, 10.0
                if t < 65.0:
                    return 100, 16.0  # +80 users in 5s
                return 20, 16.0

            # Full burst protocol (245s): 60s baseline -> 5s 5x jump -> 120s settle -> 60s recovery
            if t > 245.0:
                return None
            if t < 60.0:
                return 20, 10.0
            if t < 185.0:
                return 100, 16.0  # 20 -> 100 in 5 seconds
            return 20, 16.0

        if self.scenario == "noisy":
            if self.heavy:
                # Heavy web traffic (100 tight-wait users) fighting intense CPU+RAM stress-ng for 90s
                if t > 90.0:
                    return None
                return 100, 25.0

            total = 75.0 if self.smoke else 240.0
            if t > total:
                return None
            return 60, 10.0

        raise ValueError(f"Unknown SCENARIO '{self.scenario}'. Expected ramp, burst, or noisy.")

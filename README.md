# PSI-PID Adaptive Multi-Resource Control Experiment Suite

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.25606641.svg)](https://doi.org/10.5281/zenodo.25606641)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Official open-source implementation and reproducible benchmark suite for the paper:
> **Muhammad Qasim**, *"Feedback Control Framework for Adaptive Multi-Resource Allocation in Docker-Based Cloud Environments,"* Department of Information Technology, Riphah International University, Pakistan, 2026. **DOI:** [10.5281/zenodo.25606641](https://doi.org/10.5281/zenodo.25606641)

Complete reproducible system-building and benchmarking framework for **PSI-PID** (Six-Layer Linux cgroups v2 Pressure Stall Information + Dual Discrete PID Controller) vs. four baselines across three workload scenarios on Ubuntu 22.04/24.04 LTS (Kernel 6.1+).

## Directory Structure

```text
psi_pid_experiment/
├── docker-compose.yml              # 3-container testbed (Web API + PostgreSQL + Batch Worker)
├── app/                            # Container 1: FastAPI Web API (P95 SLO <= 200 ms, /metrics)
├── db/                             # Container 2: Stateful PostgreSQL 16 + live seeded data
├── worker/                         # Container 3: Greedy batch worker (stress-ng / ffmpeg)
├── controllers/
│   ├── cgroup_utils.py             # Shared cgroups v2 + PSI sysfs reader/writer (stdlib only)
│   ├── psi_pid.py                  # Proposed 6-layer PSI-PID controller (2s loop, <10 ms)
│   ├── static_limits.py            # Baseline 1: Static Docker hard limits
│   ├── threshold_hard.py           # Baseline 3: Hard-limit 70%/90% threshold scaling
│   └── hard_pid.py                 # Baseline 4: Hard-limit PID controller (--cpus / memory.max)
├── k3s/                            # Baseline 2: Lightweight Kubernetes HPA 70% manifests & runner
├── load/
│   ├── locustfile.py               # Locust client + Ramp (15m), 5x Burst, Noisy-Neighbor shapes
│   └── requirements.txt            # Load generator dependency (locust)
├── benchmark/
│   ├── run_experiment.py           # Automated 3-trial runner (PSI-PID & Docker baselines)
│   └── analyze_results.py          # Computes all 5 metric groups + controller overhead tables
├── scripts/
│   ├── check_env.sh                # Verifies Kernel 6.1+, unified cgroups v2, PSI, Docker, Python
│   └── setup_ubuntu.sh             # Prepares Ubuntu 22.04/24.04 host (Docker, PSI, Python, Locust)
└── tests/
    └── test_controller.py          # Unit & mock-sysfs verification for Equations (1)-(10)
```

## Quick Start (Ubuntu 22.04 / 24.04 LTS, Kernel 6.1+)

1. **Verify or setup host environment:**
   ```bash
   chmod +x scripts/*.sh k3s/*.sh
   ./scripts/check_env.sh
   # If packages or PSI are missing:
   sudo ./scripts/setup_ubuntu.sh
   ```

2. **Start the 3-container testbed:**
   ```bash
   docker compose up -d --build
   curl http://127.0.0.1:8000/health
   ```

3. **Run a quick smoke test (2-minute sanity check) with PSI-PID:**
   ```bash
   sudo python3 benchmark/run_experiment.py --methods psi_pid static --scenarios burst --trials 1 --smoke
   ```

4. **Run the full 3-trial benchmark suite (Docker methods):**
   ```bash
   sudo python3 benchmark/run_experiment.py --methods psi_pid static threshold_hard hard_pid --scenarios ramp burst noisy --trials 3
   ```

5. **Run the K3s HPA 70% baseline (Baseline 2):**
   ```bash
   sudo ./k3s/run_k3s_baseline.sh
   ```

6. **Aggregate metrics & generate paper tables:**
   ```bash
   python3 benchmark/analyze_results.py --results-dir results --out-dir results/summary
   ```

## Local Unit Verification (Works on Windows & Linux)

```bash
python -m unittest discover -s tests -v
```

## Citation (BibTeX)

```bibtex
@misc{qasim2026psipid,
  author       = {Qasim, Muhammad},
  title        = {{Feedback Control Framework for Adaptive Multi-Resource Allocation in Docker-Based Cloud Environments}},
  year         = {2026},
  publisher    = {Zenodo},
  doi          = {10.5281/zenodo.25606641},
  url          = {https://doi.org/10.5281/zenodo.25606641}
}
```

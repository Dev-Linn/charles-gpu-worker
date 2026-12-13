# charles-gpu-worker

Generic, stateless job worker for GPU cloud nodes (SaladCloud). It contains no project code,
data or credentials: a coordinator uploads a checksummed code bundle at runtime, runs
whitelisted experiment scripts and pulls their outputs.

- Python 3.12, MuJoCo 4.1.0, NumPy, SciPy, PyTorch (CUDA 12.6 wheels), g++.
- HTTP API on `[::]:8000` (IPv6 + IPv4), every route except `/ping` requires the
  `X-Charles-Token` header matching the `CHARLES_TOKEN` environment variable (>= 32 chars).
- `CHARLES_MAX_SECONDS` caps the worker lifetime; jobs are stopped when it expires.

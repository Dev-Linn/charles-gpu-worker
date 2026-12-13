# Generic Charles GPU worker. No project code, data or secrets: the coordinator uploads a
# checksummed bundle at runtime. Python 3.12 + MuJoCo 4.1.0 match the local Windows stack.
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CHARLES_WORK=/work PORT=8000 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1

RUN apt-get update && apt-get install -y --no-install-recommends g++ libgl1 libglib2.0-0 procps \
    && rm -rf /var/lib/apt/lists/*

# Physics stack pinned to the versions validated locally (mj_version 4001000).
RUN pip install mujoco==4.1.0 numpy==2.5.5 scipy==1.18.1 pydantic==2.14.4 psutil==7.2.2

# Learning stack: CUDA 12.6 wheels run on any Salad RTX 4090 driver >= 560.
ARG TORCH_INDEX=https://download.pytorch.org/whl/cu126
RUN pip install torch --index-url ${TORCH_INDEX}

# arena.py loads mujoco.dll by name; alias the Linux shared library once at build time.
RUN python - <<'EOF'
import mujoco, sys
from pathlib import Path
pkg = Path(mujoco.__file__).parent
libs = sorted(Path(sys.prefix).rglob('libmujoco.so*'))
assert libs, 'libmujoco.so missing'
alias = pkg / 'mujoco.dll'
if not alias.exists():
    alias.symlink_to(libs[0])
assert (pkg / 'include' / 'mujoco' / 'mujoco.h').exists() or list(Path(sys.prefix).rglob('mujoco/mujoco.h'))
print('mujoco', mujoco.__version__, mujoco.mj_version(), '->', libs[0])
EOF

WORKDIR /opt/charles
COPY worker.py guard_run.py install_bundle.py selftest.py ./
RUN python selftest.py --build && mkdir -p /work

EXPOSE 8000
CMD ["python", "/opt/charles/worker.py"]

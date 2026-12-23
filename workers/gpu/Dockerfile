# nvcc compiles the gsplat extension for the attached GPU. Blender stays a subprocess.
FROM node:22-bookworm-slim AS tools
RUN npm install --global @gltf-transform/cli@4.2.1 @playcanvas/splat-transform@3.13.1

FROM nvidia/cuda:12.8.1-devel-ubuntu24.04
ENV DEBIAN_FRONTEND=noninteractive \
    UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:/usr/local/cuda/bin:${PATH}" CUDA_HOME=/usr/local/cuda
RUN apt-get update && apt-get install -y --no-install-recommends \
    blender colmap ffmpeg build-essential ninja-build ca-certificates libglib2.0-0t64 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=tools /usr/local /usr/local
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /uvx /bin/
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --python 3.13 --frozen --no-dev --no-install-project
COPY src ./src
COPY contract ./contract
RUN uv sync --frozen --no-dev \
    && uv pip install torch==2.8.0 --index-url https://download.pytorch.org/whl/cu128 \
    && uv pip install 'opencv-python-headless>=4.10,<5' 'numpy>=2,<3' \
         'gsplat==1.5.3' 'setuptools<81' ninja packaging \
    && gltf-transform --version && splat-transform --version
CMD ["python", "-m", "tours360_gpu", "--help"]

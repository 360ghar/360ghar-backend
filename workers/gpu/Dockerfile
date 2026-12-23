# Build on a host without a GPU for the configured L4. Blender stays a subprocess.
FROM node:22-bookworm-slim AS tools
RUN npm install --global @gltf-transform/cli@4.2.1 @playcanvas/splat-transform@3.13.1

FROM nvidia/cuda:12.8.1-devel-ubuntu24.04
ARG TORCH_CUDA_ARCH_LIST=8.9
ENV TORCH_CUDA_ARCH_LIST=${TORCH_CUDA_ARCH_LIST} DEBIAN_FRONTEND=noninteractive \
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
         'setuptools<81' ninja packaging pip wheel \
    && uv pip install --no-build-isolation --no-binary gsplat 'gsplat==1.5.3'
# Modal installs its ASGI dependencies into this interpreter. uv does not
# seed pip by default. Keep the build probes independent of the NVIDIA driver.
RUN python -m pip --version \
    && python -c 'import cv2, torch, tours360_gpu; from gsplat import rasterization, csrc; assert callable(rasterization) and torch.version.cuda == "12.8"' \
    && nvcc --version && ninja --version \
    && ffmpeg -version && ffprobe -version \
    && gltf-transform --version && splat-transform --version \
    && blender -b -t 1 --factory-startup --disable-autoexec --python-exit-code 1 \
         --python-expr 'import bpy, _cycles; assert bpy.context.preferences.addons.get("cycles"); assert bpy.ops.export_scene.gltf.get_rna_type(); bpy.context.scene.render.engine="CYCLES"' \
    && colmap feature_extractor -h 2>&1 | grep -F -- '--SiftExtraction.use_gpu' \
    && colmap sequential_matcher -h 2>&1 | grep -F -- '--SiftMatching.use_gpu' \
    && colmap point_triangulator -h 2>&1 | grep -F -- '--Mapper.num_threads' \
    && colmap point_triangulator -h 2>&1 | grep -F -- '--refine_intrinsics'
CMD ["python", "-m", "tours360_gpu", "--help"]

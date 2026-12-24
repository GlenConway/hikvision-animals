FROM python:3.12-slim

# CPU by default. For an NVIDIA card: TORCH_INDEX=https://download.pytorch.org/whl/cu126
# 2.14 is the last PyTorch that runs on GTX 10-series cards, so do not raise it for those.
ARG TORCH_INDEX=https://download.pytorch.org/whl/cpu
ARG TORCH_VERSION=2.14.1

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# Two copies of OpenCV get installed; keep the one that needs no display libraries.
RUN pip install --no-cache-dir torch==${TORCH_VERSION} torchvision --index-url ${TORCH_INDEX} \
 && pip install --no-cache-dir -r requirements.txt \
 && pip uninstall -y opencv-python opencv-python-headless \
 && pip install --no-cache-dir opencv-python-headless

# Models are part of the image (about 500 MB), so nothing is downloaded at run time.
# ModelInfo fetches MegaDetector, which the SpeciesNet download only links to.
RUN python -c "import kagglehub, shutil; from speciesnet.utils import ModelInfo; \
shutil.copytree(kagglehub.model_download('google/speciesnet/pyTorch/v4.0.3a/1'), '/models/speciesnet'); \
ModelInfo('/models/speciesnet')" \
 && rm -rf /root/.cache

COPY hikanimals hikanimals
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data MODEL_DIR=/models/speciesnet
VOLUME /data
EXPOSE 8080 8081
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8080\")}/healthz', timeout=8)"
CMD ["python", "-m", "hikanimals"]

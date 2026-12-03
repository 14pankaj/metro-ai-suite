# Gas Detection (Multimodal) — Use Case

Fused image + sensor classification for the gas-detection dataset (Mendeley),
using a trained image classifier through DL Streamer `gvaclassify`, a sensor
MLP through OpenVINO Runtime, and weighted late fusion.

> **Use-case name vs. folder**: the use case is named `gas-detection` (pass
> `--use-case gas-detection` to `setup.sh`, `scripts/download_llm_model.sh`,
> and `scripts/download_and_prep_data.py`), while its files live in
> `apps/gas-detection-multimodal/`. The scripts locate the folder via its
> `.env_gas-detection` file; `configs/agents.yaml`'s `use_case_id` and the
> prompt file (`prompts/gas-detection.txt`) use the same name.

## Pipeline overview

DL Streamer classifies each frame of `datastream.mp4`. The detection service
uses `frame_manifest.json` to match each frame to its source image and sensor
CSV row, runs the sensor MLP, and combines the image and sensor probabilities
with weights of 0.6 and 0.4. Fused results are stored with per-modality
confidence values, then a batch-complete event triggers the agent workflow.

Fusion requires all four normalized image probabilities. Missing, malformed,
or mismatched outputs fail the run rather than substituting a confidence value.
Validate the trained model and the complete pipeline on the target hardware
before deployment; service health alone does not establish prediction accuracy.

## Prepare the trained image classifier

The sensor model is included at `models/sensor_mlp/`. The trained image classifier
is **not included** and must be trained or supplied before deployment. A generic
YOLO detector cannot replace it.

The following commands train a YOLOv8s classifier with 640×640 images and export
it to OpenVINO IR.

From the component root, prepare the gas dataset and create a dedicated training
environment. The pipeline-defect dataset cannot be used for this classifier.
Review [Dataset Attribution](#dataset-attribution) before downloading.

```bash
make prepare-data USE_CASE=gas-detection \
    DATASET_URL="https://data.mendeley.com/public-api/zip/zkwgkjkjn9/download/2" && \
python3 -m venv .venv-gas-training && \
source .venv-gas-training/bin/activate && \
python -m pip install -r apps/gas-detection-multimodal/requirements-model.txt && \
python apps/gas-detection-multimodal/prepare_model.py dataset \
    datasets/gas_detection/images "$PWD/datasets/gas_classification"
```

The adapter copies the existing train/validation split into the class-directory
layout Ultralytics requires, preserving the flat inference validation directory
and frame manifest. The `data` argument below is the **parent** of both `train/`
and `val/`. Each split must contain Mixture, NoGas, Perfume, Smoke.
Downloading the dataset alone does not create this layout: the
`prepare_model.py dataset` command is required. If `datasets/gas_classification` was already
prepared successfully, reuse it instead of running the adapter again.

After dataset preparation succeeds, launch training only on suitable, available
hardware. Run the following block in the same shell from the component root.
Absolute paths prevent Ultralytics settings from redirecting datasets and runs.
A unique run name avoids reusing the checkpoint from an earlier attempt.

```bash
DATA_DIR="$PWD/datasets/gas_classification"
PROJECT_DIR="$PWD/runs/gas-classification"
RUN_NAME="train-$(date +%Y%m%d-%H%M%S)-$$"
WEIGHTS_DIR="$PROJECT_DIR/$RUN_NAME/weights"

test -d "$DATA_DIR/train" && test -d "$DATA_DIR/val" && \
yolo classify train model=yolov8s-cls.yaml pretrained=False \
    data="$DATA_DIR" imgsz=640 epochs=50 batch=16 \
    device=cpu seed=42 deterministic=True workers=0 \
    project="$PROJECT_DIR" name="$RUN_NAME" && \
yolo classify val model="$WEIGHTS_DIR/best.pt" \
    data="$DATA_DIR" imgsz=640 device=cpu && \
yolo export model="$WEIGHTS_DIR/best.pt" \
    format=openvino imgsz=640 batch=1 dynamic=False half=False int8=False && \
python apps/gas-detection-multimodal/prepare_model.py install \
    "$WEIGHTS_DIR/best_openvino_model/best.xml" && \
python apps/gas-detection-multimodal/prepare_model.py validate
```

Training must finish and produce `best.pt` before validation or export can run.
The chained commands stop if a preceding step fails. The checkpoint and export
paths refer to the unique training run created by this block.

This initializes the YOLOv8s-cls architecture from YAML
instead of downloading/deserializing an unverified pretrained checkpoint. Only
load checkpoints produced by your own trusted training job. Training from scratch
can require more epochs; 50 epochs does not guarantee acceptable accuracy. Review the
held-out confusion matrix/per-class recall and establish acceptance criteria
before deployment. Retain the dataset split, package versions (`pip freeze`),
training arguments, checkpoint hashes, and validation report for reproducibility;
hardware/version differences can still affect results. Ultralytics has its own
[license requirements](https://www.ultralytics.com/license).

Alternatively, install a trusted, previously gas-trained Ultralytics IR with
`prepare_model.py install /path/to/export.xml` (matching `.bin` required).
The validator checks class-label metadata, input/output shape, and normalized
probabilities on CPU probes; it does **not** certify provenance or accuracy.
It refuses to overwrite existing model files. Never supply an untrusted IR.

Both routes install `models/image/model.xml` and `models/image/model.bin`.
The deployment contract is:

- float32 NCHW `[1,3,640,640]`, RGB channels, pixel values divided by 255;
- bilinear resize of the shortest image edge to 640, then center crop 640×640
  (not letterbox/stretch; mean 0, standard deviation 1);
- output `[1,4]` probabilities in **Mixture, NoGas, Perfume, Smoke** order;
- the classification head already applies softmax: do not apply it again.

These transforms follow Ultralytics 8.4.52 `classify_transforms`. Verify numerical
agreement between the exported model and DL Streamer on representative frames.

`scripts/download_llm_model.sh --use-case gas-detection --detector-only` validates
the installed classifier without starting model-download. The normal gas command
validates it **before** downloading the LLM; it never downloads YOLO11 weights.
Activate the environment containing OpenVINO before running either command.
`python3 apps/gas-detection-multimodal/prepare_model.py --check` is the lightweight,
standard-library-only startup check: it validates IR shape, class metadata and
weight-file bounds without compiling or running the model. It does not replace
the `validate` command's numerical inference probes.

## Deploying

Complete model preparation and validation above first.

```bash
source setup.sh --use-case gas-detection
```

Then trigger a classification run (runs the DL Streamer image-classification
pipeline over the video once, fuses each frame with its paired sensor row,
and persists results):

```bash
curl -X POST http://localhost:8080/api/detection/run-multimodal \
     -H "Content-Type: application/json" \
     -d '{"device":"CPU","config_path":"/app/configs/gas_detection.docker.json"}'
```

Check status and results:

```bash
curl "http://localhost:8080/api/detection/status/<run_id>"
curl "http://localhost:8080/api/storage/detections?limit=10"
```

**Note**: after any code change to `detection-service` or `storage-service`,
rebuild before `up` — `setup.sh` does not pass `--build` automatically:

```bash
docker compose -f docker/compose.base.yaml -f docker/compose.telemetry.yaml \
  -f docker/compose.detection.yaml -f docker/compose.agents.yaml \
  -f docker/compose.ui.yaml build apm-detection apm-storage
```

(Run this in the same shell right after `source setup.sh ...` — the
`USE_CASE_MODELS_DIR`/`USE_CASE_CONFIGS_DIR`/`REGISTRY` env vars it exports do
not persist across separate shells/processes.)

## Dataset Attribution

Read the shared [Data Attribution and Disclaimers](../../DATASET_ATTRIBUTION.txt)
before obtaining or using the dataset. Section 2, **MultimodalGasData**, contains
the approved attribution, publisher-declared CC BY 4.0 license information, and
limitations for the Mendeley Version 2 dataset used by this use case.

## Regenerating the dataset

```bash
python scripts/download_and_prep_data.py \
    "https://data.mendeley.com/public-api/zip/zkwgkjkjn9/download/2" \
    --use-case gas-detection
```

This also (re)generates `resources/videos/datastream.mp4` and
`datasets/gas_detection/images/val/frame_manifest.json` (the frame-index ->
filename mapping the DL Streamer pipeline's per-frame results are re-joined
to sensor CSV rows through).

## Trying it locally (outside Docker)

Uses `configs/gas_detection.local.json` (repo-root-relative paths) instead of
`configs/gas_detection.docker.json` (container paths, used above). Requires
the DL Streamer Pipeline Server + MQTT broker to be reachable (e.g. via
`docker compose ... up dlstreamer-pipeline-server mqtt-broker`):

```python
import sys
sys.path.insert(0, "services/detection-service")
from src.utility.multimodal_runner import load_config, run_multimodal_classification

config = load_config("apps/gas-detection-multimodal/configs/gas_detection.local.json")
results = run_multimodal_classification(config, device="CPU")
for r in results:
    print(r["source"], r["label"], r["confidence"])
```


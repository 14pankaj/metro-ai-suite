# Gas Detection (Multimodal) — Use Case

Fused image + sensor classification for the gas-detection dataset (Mendeley),
reusing logic ported from the upstream reference implementation
([intel/predictive-maintenance-pipeline](https://github.com/intel/predictive-maintenance-pipeline))
and plugged into this repo's detection-service, with the image branch now
running as a real DL Streamer `gvaclassify` pipeline (mirroring
`pipeline-defect-detection`'s `gvadetect` pipeline).

> **Use-case name vs. folder**: the use case is named `gas-detection` (pass
> `--use-case gas-detection` to `setup.sh`, `scripts/download_llm_model.sh`,
> and `scripts/download_and_prep_data.py`), while its files live in
> `apps/gas-detection-multimodal/`. The scripts locate the folder via its
> `.env_gas-detection` file; `configs/agents.yaml`'s `use_case_id` and the
> prompt file (`prompts/gas-detection.txt`) use the same name.

## Status: trained image artifact required before deployment

**What works today** (see `docs/user-guide/multimodal-pipeline-plan.md` for
full history):

- `configs/pipeline-server-config.json` — `gas_detection_multimodal`/`_gpu`/`_npu`
  pipeline definitions running `gvaclassify` (whole-frame classification,
  `inference-region=full-frame`) over the generated `datastream.mp4`,
  publishing per-frame results to a dedicated MQTT topic
  (`apm/gas-image-classifications`).
- `services/detection-service/src/utility/{sensor_classifier,fusion,
  dlstreamer_mqtt_collector}.py` — ported/unit-tested inference/fusion logic,
  plus an ephemeral MQTT collector that gathers one run's worth of per-frame
  classifications without ever writing them to storage-service on their own.
- `services/detection-service/src/utility/multimodal_runner.py` — config-driven
  orchestrator: runs the DL Streamer pipeline over the video once, re-joins
  each frame to its source image filename via `frame_manifest.json`
  (frame_id -> filename, written alongside the video by
  `scripts/download_and_prep_data.py`), classifies the paired sensor row,
  fuses per sample, and persists results to storage-service via the additive
  `image_confidence`, `sensor_confidence`, `sensor_raw_json`, `source` columns.
- `POST /detection/run-multimodal` on detection-service — same
  single-run-lock / "batch-complete" MQTT handoff contract as the existing
  `POST /detection/run` (video) path, so the agent-service reacts identically
  regardless of which path produced a batch.
- The sensor model is checked in at `models/sensor_mlp/`. The trained image
  classifier is **not distributed in this checkout**. Prepare it as described
  below; a generic YOLO11n detector cannot classify gas types. Historical
  accuracy figures do not validate a newly trained model.
- Full stack deployable via `setup.sh --use-case gas-detection`:
  storage-service, detection-service (with the multimodal endpoint),
  agent-service (rule-based fallback reasoning), ui-service, nginx,
  dlstreamer-pipeline-server. Runtime health does not establish model accuracy.

**Not yet done**:

- UI (`ui-service`) has no dedicated surface for per-modality confidence yet
  — trigger a run via `curl` (see below) until that's built.
- Validate the trained export and a real DL Streamer/MQTT run on target hardware.
  Fusion requires all four normalized probabilities; missing, malformed, or
  mismatched outputs fail the run rather than approximating a vector from top-1.

## Prepare the trained image classifier

The upstream [training recipe](https://github.com/intel/predictive-maintenance-pipeline/blob/3ec0a9bb3ef49ac8042dfe18804f6bf8f895d1e3/docs/user-guide/training_recipe.md)
uses YOLOv8s **classification**, 640×640 images, and 50 epochs. At the reviewed
revision, upstream publishes class metadata but no gas XML/BIN/checkpoint and
has no release assets. Therefore this repository does not automatically
download or claim to supply trained gas weights.

Run the dataset preparation below first. Then, from the component root, create
a dedicated training environment:

```bash
python3 -m venv .venv-gas-training
source .venv-gas-training/bin/activate
python -m pip install -r apps/gas-detection-multimodal/requirements-model.txt
python apps/gas-detection-multimodal/prepare_model.py dataset \
    datasets/gas_detection/images datasets/gas_classification
```

The adapter copies the existing train/validation split into the class-directory
layout Ultralytics requires, preserving the flat inference validation directory
and frame manifest. Unlike the upstream example, `data` below is the **parent**
of both `train/` and `val/`. Each split must contain Mixture, NoGas, Perfume, Smoke.

Explicitly launch training only on suitable, available hardware:

```bash
yolo classify train model=yolov8s-cls.yaml pretrained=False \
    data=datasets/gas_classification imgsz=640 epochs=50 batch=16 \
    device=cpu seed=42 deterministic=True workers=0 \
    project=runs/gas-classification name=train
yolo classify val model=runs/gas-classification/train/weights/best.pt \
    data=datasets/gas_classification imgsz=640 device=cpu
yolo export model=runs/gas-classification/train/weights/best.pt \
    format=openvino imgsz=640 batch=1 dynamic=False half=False int8=False
python apps/gas-detection-multimodal/prepare_model.py install \
    runs/gas-classification/train/weights/best_openvino_model/best.xml
python apps/gas-detection-multimodal/prepare_model.py validate
```

This intentionally initializes the upstream YOLOv8s-cls architecture from YAML
instead of downloading/deserializing an unverified pretrained checkpoint. Only
load checkpoints produced by your own trusted training job. Training from scratch
can require more epochs and does **not** promise upstream accuracy. Review the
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
curl http://localhost:8080/api/detection/status/<run_id>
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


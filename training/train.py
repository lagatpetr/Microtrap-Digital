"""Fine-tune and evaluate a trusted YOLO detection checkpoint on an external GPU."""
import argparse
import json
import re
from hashlib import file_digest
from pathlib import Path


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-model", required=True, type=Path, help="Trusted local detection .pt file")
    parser.add_argument("--dataset", required=True, type=Path, help="Labelled YOLO dataset YAML")
    parser.add_argument("--version", required=True, help="Version name for this model run")
    parser.add_argument("--epochs", type=positive, default=50)
    parser.add_argument("--image-size", type=positive, default=640)
    parser.add_argument("--batch-size", type=positive, default=8)
    parser.add_argument("--device", default="0", help="GPU index or cpu")
    parser.add_argument("--output", type=Path, default=Path("runs/microtrap"))
    parser.add_argument("--test", action="store_true", help="Evaluate the held-out test split as well")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", args.version):
        parser.error("version must be 1–64 characters using letters, numbers, dots, underscores, or hyphens")
    if not args.base_model.is_file() or args.base_model.suffix != ".pt":
        parser.error("base-model must point to a trusted local .pt file")
    if not args.dataset.is_file():
        parser.error("dataset YAML file does not exist")

    from ultralytics import YOLO

    settings = dict(data=str(args.dataset.resolve()), imgsz=args.image_size,
                    batch=args.batch_size, device=args.device)
    model = YOLO(str(args.base_model.resolve()))
    if model.task != "detect":
        parser.error("base-model must be an object detection checkpoint")
    model.train(**settings, epochs=args.epochs, project=str(args.output.resolve()),
                name=args.version, exist_ok=False, seed=42)
    run = Path(model.trainer.save_dir)
    checkpoint = YOLO(str(run / "weights" / "best.pt"))
    summary = {"version": args.version, "input_image_size": args.image_size, "classes": checkpoint.names}
    for split in (("val", "test") if args.test else ("val",)):
        result = checkpoint.val(**settings, split=split, project=str(run), name=f"evaluation-{split}")
        summary[split] = {
            "precision": float(result.box.mp), "recall": float(result.box.mr),
            "mAP50": float(result.box.map50), "mAP50-95": float(result.box.map),
            "per_class": result.summary(),
        }
    model_path = Path(checkpoint.export(format="onnx", imgsz=args.image_size, device=args.device,
                                       dynamic=False, half=False, nms=False))
    summary["onnx_file"] = str(model_path.relative_to(run))
    with model_path.open("rb") as artifact:
        summary["onnx_sha256"] = file_digest(artifact, "sha256").hexdigest()
    (run / "metrics.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    print(f"Evaluation and exported model saved in {run}")


if __name__ == "__main__":
    main()

"""CPU inference for a raw Ultralytics YOLOv8/YOLO11 detection export."""
import ast
import io

import numpy as np
import onnxruntime as ort
from PIL import Image


class YoloDetector:
    def __init__(self, path, expected_classes, threshold):
        self.threshold = threshold
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
        inputs = self.session.get_inputs()
        outputs = self.session.get_outputs()
        metadata = self.session.get_modelmeta().custom_metadata_map
        if (len(inputs) != 1 or len(outputs) != 1 or inputs[0].type != "tensor(float)"
                or metadata.get("task") != "detect"):
            raise ValueError("Use a float32 Ultralytics detection ONNX export.")
        shape = inputs[0].shape
        if (len(shape) != 4 or shape[:2] != [1, 3]
                or any(type(size) is not int or not 32 <= size <= 1536 for size in shape[2:])):
            raise ValueError("Export a fixed batch-one detection model with an input size up to 1536 pixels.")
        try:
            names = ast.literal_eval(metadata["names"])
        except (KeyError, ValueError, SyntaxError) as error:
            raise ValueError("The ONNX export is missing its class metadata.") from error
        expected = [label.strip().casefold() for label in expected_classes]
        if (not isinstance(names, dict) or set(names) != set(range(len(expected)))
                or any(not isinstance(names[index], str) or names[index].strip().casefold() != label
                       for index, label in enumerate(expected))):
            raise ValueError("The detector class names and order must match the registered dataset.")
        output_shape = outputs[0].shape
        if (len(output_shape) != 3 or output_shape[0] != 1
                or output_shape[1] != 4 + len(expected)):
            raise ValueError("Export raw YOLO detection output with NMS and end-to-end output disabled.")
        self.labels = expected
        self.input_name = inputs[0].name
        self.height, self.width = shape[2:]

    def detect(self, jpeg):
        with Image.open(io.BytesIO(jpeg)) as original:
            width, height = original.size
            scale = min(self.width / width, self.height / height)
            resized_width = max(1, round(width * scale))
            resized_height = max(1, round(height * scale))
            left = (self.width - resized_width) // 2
            top = (self.height - resized_height) // 2
            image = Image.new("RGB", (self.width, self.height), (114, 114, 114))
            image.paste(original.convert("RGB").resize((resized_width, resized_height), Image.Resampling.BILINEAR),
                        (left, top))
        tensor = np.asarray(image, dtype=np.float32).transpose(2, 0, 1)[None, ...] / 255
        raw = self.session.run(None, {self.input_name: tensor})[0][0].T
        probabilities = raw[:, 4:]
        if not np.isfinite(raw).all() or np.any(probabilities < 0) or np.any(probabilities > 1):
            raise ValueError("The model returned invalid coordinates or scores.")
        classes = probabilities.argmax(axis=1)
        scores = probabilities.max(axis=1)
        selected = scores >= self.threshold
        centers, sizes = raw[selected, :2], raw[selected, 2:4]
        classes, scores = classes[selected], scores[selected]
        boxes = np.concatenate((centers - sizes / 2, centers + sizes / 2), axis=1)
        boxes -= [left, top, left, top]
        boxes /= [resized_width, resized_height, resized_width, resized_height]
        boxes = np.clip(boxes, 0, 1)
        valid = np.all(boxes[:, 2:] > boxes[:, :2], axis=1)
        boxes, classes, scores = boxes[valid], classes[valid], scores[valid]
        indices = scores.argsort()[::-1]
        detections = []
        area = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
        while indices.size and len(detections) < 300:
            current = indices[0]
            detections.append({
                "label": self.labels[classes[current]],
                "confidence": float(scores[current]),
                "box": boxes[current].tolist(),
            })
            others = indices[1:]
            overlap = (np.minimum(boxes[current, 2:], boxes[others, 2:])
                       - np.maximum(boxes[current, :2], boxes[others, :2]))
            intersection = np.maximum(overlap, 0).prod(axis=1)
            iou = intersection / (area[current] + area[others] - intersection)
            indices = others[iou <= .45]
        return detections

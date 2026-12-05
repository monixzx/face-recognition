"""OpenCV-based face detection, biometric template generation, encryption, and matching."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np
from flask import current_app

from app.security import decrypt_bytes, encrypt_bytes

ALGORITHM_VERSION = "opencv-lbphog-v1"
FACE_SIZE = (128, 128)


@dataclass
class FaceDetectionResult:
    ok: bool
    message: str
    face_count: int = 0
    quality_score: float = 0.0
    embedding: Optional[np.ndarray] = None
    bbox: Optional[Tuple[int, int, int, int]] = None


@dataclass
class FaceMatchResult:
    matched: bool
    status: str  # "auto_matched", "needs_verification", "unrecognized", "no_face", "multiple_faces", "low_quality", "error"
    message: str
    student_pk: Optional[int] = None
    student_code: Optional[str] = None
    student_name: Optional[str] = None
    confidence: float = 0.0
    bbox: Optional[Tuple[int, int, int, int]] = None


@dataclass
class MultiFaceMatchResult:
    ok: bool
    status: str  # "faces_processed", "no_face", "error"
    message: str
    face_count: int = 0
    results: List[FaceMatchResult] = field(default_factory=list)


class FaceRecognitionService:
    """Stateless OpenCV biometric processor with encrypted template storage."""

    def __init__(self) -> None:
        cv2_dir = Path(cv2.__file__).resolve().parent
        cascade_path = cv2_dir / "data" / "haarcascade_frontalface_default.xml"
        if hasattr(cv2, "CascadeClassifier") and cascade_path.is_file():
            self._face_cascade = cv2.CascadeClassifier(str(cascade_path))
        else:
            self._face_cascade = None

        if hasattr(cv2, "HOGDescriptor"):
            self._hog = cv2.HOGDescriptor(
                _winSize=(128, 128),
                _blockSize=(32, 32),
                _blockStride=(16, 16),
                _cellSize=(16, 16),
                _nbins=9,
            )
        else:
            self._hog = None

    @staticmethod
    def decode_image_data(image_payload: str | bytes) -> Optional[np.ndarray]:
        """Decode base64 data URL or raw bytes into an OpenCV BGR image."""
        try:
            if isinstance(image_payload, str):
                raw = image_payload.strip()
                if "," in raw and raw.startswith("data:"):
                    raw = raw.split(",", 1)[1]
                binary = base64.b64decode(raw, validate=True)
            else:
                binary = image_payload

            if not binary or len(binary) > 6 * 1024 * 1024:
                return None

            arr = np.frombuffer(binary, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            return img
        except Exception:
            return None

    def _compute_lbp_grid_hist(self, gray_face: np.ndarray, grid_x: int = 4, grid_y: int = 4) -> np.ndarray:
        """Compute spatial 4x4 grid Local Binary Pattern histogram."""
        h, w = gray_face.shape
        padded = np.pad(gray_face, 1, mode="edge")
        center = padded[1:-1, 1:-1]
        lbp = np.zeros_like(center, dtype=np.uint8)

        neighbors = [
            (-1, -1, 7), (-1, 0, 6), (-1, 1, 5),
            (0, 1, 4), (1, 1, 3), (1, 0, 2),
            (1, -1, 1), (0, -1, 0),
        ]
        for dy, dx, bit in neighbors:
            shifted = padded[1 + dy: 1 + dy + h, 1 + dx: 1 + dx + w]
            lbp |= ((shifted >= center).astype(np.uint8) << bit)

        # Reduce 256 bins to 32 quantized bins per cell for compact robustness
        quantized = (lbp // 8).astype(np.uint8)
        cell_h = h // grid_y
        cell_w = w // grid_x
        hists: List[np.ndarray] = []
        for gy in range(grid_y):
            for gx in range(grid_x):
                cell = quantized[gy * cell_h:(gy + 1) * cell_h, gx * cell_w:(gx + 1) * cell_w]
                hist = np.bincount(cell.ravel(), minlength=32).astype(np.float32)
                norm = np.linalg.norm(hist) + 1e-6
                hists.append(hist / norm)
        return np.concatenate(hists)

    def _extract_embedding(self, gray_face_roi: np.ndarray) -> np.ndarray:
        """Generate an L2-normalized composite biometric feature vector from aligned face ROI."""
        resized = cv2.resize(gray_face_roi, FACE_SIZE, interpolation=cv2.INTER_AREA)

        # Illumination normalization via CLAHE + mild smoothing
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        norm_face = clahe.apply(resized)
        smooth_face = cv2.GaussianBlur(norm_face, (3, 3), 0)

        # 1) Spatial LBP texture descriptor (512 dims)
        lbp_vec = self._compute_lbp_grid_hist(smooth_face)

        # 2) HOG structural gradient descriptor
        if self._hog is not None:
            hog_vec = np.asarray(self._hog.compute(smooth_face), dtype=np.float32).ravel()
        else:
            hog_vec = self._compute_numpy_hog(smooth_face)
        hog_vec = hog_vec / (np.linalg.norm(hog_vec) + 1e-6)

        # 3) Zero-mean downsampled appearance descriptor (16x16 = 256 dims)
        tiny = cv2.resize(smooth_face, (16, 16), interpolation=cv2.INTER_AREA).astype(np.float32).ravel()
        tiny = tiny - float(np.mean(tiny))
        tiny = tiny / (np.linalg.norm(tiny) + 1e-6)

        combined = np.concatenate([0.45 * lbp_vec, 0.40 * hog_vec, 0.15 * tiny]).astype(np.float32)
        combined = combined / (np.linalg.norm(combined) + 1e-6)
        return combined

    def _evaluate_face_roi(self, gray: np.ndarray, bbox: Tuple[int, int, int, int]) -> FaceDetectionResult:
        """Crop, quality-check, and extract embedding for a single detected face bounding box."""
        x, y, w, h = bbox
        # Tight inner crop (reduce background hair/ear variance)
        pad_x = int(w * 0.08)
        pad_y = int(h * 0.08)
        x1 = max(0, x + pad_x)
        y1 = max(0, y + pad_y)
        x2 = min(gray.shape[1], x + w - pad_x)
        y2 = min(gray.shape[0], y + h - pad_y)
        roi = gray[y1:y2, x1:x2]

        if roi.size == 0:
            return FaceDetectionResult(ok=False, face_count=1, bbox=bbox, message="Face region out of bounds.")

        # Sharpness / blur check (Laplacian variance)
        lap_var = float(cv2.Laplacian(cv2.resize(roi, FACE_SIZE), cv2.CV_64F).var())
        if lap_var < 22.0:
            return FaceDetectionResult(
                ok=False,
                face_count=1,
                quality_score=round(min(lap_var / 150.0, 1.0), 3),
                bbox=bbox,
                message="Image is too blurry. Hold steady and ensure proper focus.",
            )

        brightness = float(np.mean(roi))
        if brightness < 35.0:
            return FaceDetectionResult(
                ok=False,
                face_count=1,
                bbox=bbox,
                message="Lighting is too dark. Move to a brighter area.",
            )

        embedding = self._extract_embedding(roi)
        size_factor = min(w / 180.0, 1.0)
        sharp_factor = min(lap_var / 140.0, 1.0)
        quality = round(0.5 * size_factor + 0.5 * sharp_factor, 3)

        return FaceDetectionResult(
            ok=True,
            message="Single clear face verified.",
            face_count=1,
            quality_score=quality,
            embedding=embedding,
            bbox=bbox,
        )

    @staticmethod
    def _compute_numpy_hog(gray_face: np.ndarray) -> np.ndarray:
        """Pure OpenCV/NumPy HOG fallback when cv2.HOGDescriptor is unavailable."""
        gx = cv2.Sobel(gray_face, cv2.CV_32F, 1, 0, ksize=1)
        gy = cv2.Sobel(gray_face, cv2.CV_32F, 0, 1, ksize=1)
        mag, ang = cv2.cartToPolar(gx, gy, angleInDegrees=True)
        ang = np.mod(ang, 180.0)
        cell_size = 16
        nbins = 9
        bin_width = 180.0 / nbins
        bin_idx = np.clip((ang / bin_width).astype(np.int32), 0, nbins - 1)
        gy_cells = gray_face.shape[0] // cell_size
        gx_cells = gray_face.shape[1] // cell_size
        cell_hists = np.zeros((gy_cells, gx_cells, nbins), dtype=np.float32)
        for cy in range(gy_cells):
            for cx in range(gx_cells):
                m = mag[cy * cell_size:(cy + 1) * cell_size, cx * cell_size:(cx + 1) * cell_size].ravel()
                b = bin_idx[cy * cell_size:(cy + 1) * cell_size, cx * cell_size:(cx + 1) * cell_size].ravel()
                cell_hists[cy, cx] = np.bincount(b, weights=m, minlength=nbins)
        blocks = []
        for by in range(gy_cells - 1):
            for bx in range(gx_cells - 1):
                blk = cell_hists[by:by + 2, bx:bx + 2].ravel()
                blocks.append(blk / (np.linalg.norm(blk) + 1e-6))
        return np.concatenate(blocks).astype(np.float32)

    def detect_single_face(self, image_bgr: Optional[np.ndarray]) -> FaceDetectionResult:
        """Verify image contains exactly one clear detectable face and return embedding."""
        if image_bgr is None or image_bgr.size == 0:
            return FaceDetectionResult(ok=False, message="Invalid or unreadable camera frame.")

        if self._face_cascade is None or self._face_cascade.empty():
            return FaceDetectionResult(
                ok=False,
                face_count=0,
                message="No face detected (OpenCV Haar cascade detector is unavailable in this runtime).",
            )

        gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
        # Equalize lightly to improve detection under classroom lighting
        gray_eq = cv2.equalizeHist(gray)

        faces = self._face_cascade.detectMultiScale(
            gray_eq,
            scaleFactor=1.12,
            minNeighbors=5,
            minSize=(72, 72),
        )

        face_count = len(faces)
        if face_count == 0:
            return FaceDetectionResult(
                ok=False,
                face_count=0,
                message="No face detected. Face the camera directly in good lighting.",
            )
        if face_count > 1:
            return FaceDetectionResult(
                ok=False,
                face_count=face_count,
                message=f"{face_count} faces detected. Ensure only one student is in front of the camera.",
            )

        x, y, w, h = [int(v) for v in faces[0]]
        return self._evaluate_face_roi(gray, (x, y, w, h))

    def detect_multiple_faces(
        self,
        image_bgr: Optional[np.ndarray],
        max_faces: int = 12,
    ) -> Tuple[bool, str, List[FaceDetectionResult]]:
        """Detect up to max_faces faces in a single frame and evaluate each ROI independently."""
        if image_bgr is None or image_bgr.size == 0:
            return False, "Invalid or unreadable camera frame.", []

        if self._face_cascade is None or self._face_cascade.empty():
            return False, "No faces detected (OpenCV Haar cascade detector is unavailable in this runtime).", []

        gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
        gray_eq = cv2.equalizeHist(gray)

        faces = self._face_cascade.detectMultiScale(
            gray_eq,
            scaleFactor=1.1,
            minNeighbors=5,
            minSize=(54, 54),
        )

        if len(faces) == 0:
            return False, "No faces detected. Have students face the camera directly in good lighting.", []

        # Order detections left-to-right so UI bounding boxes and lists are deterministic
        ordered_boxes = sorted(
            ((int(x), int(y), int(w), int(h)) for (x, y, w, h) in faces),
            key=lambda box: (box[0], box[1]),
        )[:max_faces]

        detections = [self._evaluate_face_roi(gray, bbox) for bbox in ordered_boxes]
        return True, f"Detected {len(detections)} face(s).", detections

    def build_encrypted_template(self, frames: List[str | bytes]) -> Tuple[bool, str, Optional[Dict]]:
        """Process 1-5 frames, verify consistency, and return encrypted biometric template payload."""
        if not frames:
            return False, "No camera frames received for face registration.", None

        embeddings: List[np.ndarray] = []
        qualities: List[float] = []

        for idx, frame in enumerate(frames, start=1):
            img = self.decode_image_data(frame)
            res = self.detect_single_face(img)
            if not res.ok or res.embedding is None:
                return False, f"Sample {idx}: {res.message}", None
            embeddings.append(res.embedding)
            qualities.append(res.quality_score)

        # Verify all captured samples belong to the same person during capture
        if len(embeddings) > 1:
            base = embeddings[0]
            for idx, emb in enumerate(embeddings[1:], start=2):
                sim = float(np.dot(base, emb))
                if sim < 0.65:
                    return (
                        False,
                        f"Sample {idx} differed too much from Sample 1 (similarity {sim:.2f}). Keep the same student steady.",
                        None,
                    )

        mean_vec = np.mean(np.stack(embeddings, axis=0), axis=0)
        mean_vec = mean_vec / (np.linalg.norm(mean_vec) + 1e-6)

        payload_dict = {
            "v": ALGORITHM_VERSION,
            "samples": len(embeddings),
            "vec": [round(float(v), 6) for v in mean_vec.tolist()],
        }
        serialized = json.dumps(payload_dict, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(serialized).hexdigest()
        encrypted = encrypt_bytes(serialized)

        retention_days = int(current_app.config.get("DATA_RETENTION_DAYS", 1095))
        expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=retention_days)

        return True, "Biometric template generated and encrypted.", {
            "encrypted_template": encrypted,
            "template_hash": digest,
            "algorithm_version": ALGORITHM_VERSION,
            "samples_count": len(embeddings),
            "quality_score": round(float(np.mean(qualities)), 3),
            "retention_expires_at": expires_at,
        }

    @staticmethod
    def decrypt_template_vector(encrypted_template: bytes, expected_hash: str) -> Optional[np.ndarray]:
        """Decrypt and integrity-verify stored biometric template."""
        try:
            raw = decrypt_bytes(encrypted_template)
            if hashlib.sha256(raw).hexdigest() != expected_hash:
                return None
            data = json.loads(raw.decode("utf-8"))
            vec = np.asarray(data["vec"], dtype=np.float32)
            norm = float(np.linalg.norm(vec))
            if norm <= 1e-6:
                return None
            return vec / norm
        except Exception:
            return None

    def _decrypt_candidates(
        self,
        candidates: List[Tuple[int, str, str, bytes, str]],
    ) -> List[Tuple[int, str, str, np.ndarray]]:
        """Decrypt and integrity-verify candidate biometric templates once per frame."""
        decrypted: List[Tuple[int, str, str, np.ndarray]] = []
        for student_pk, student_code, student_name, enc_tpl, tpl_hash in candidates:
            ref_vec = self.decrypt_template_vector(enc_tpl, tpl_hash)
            if ref_vec is not None:
                decrypted.append((student_pk, student_code, student_name, ref_vec))
        return decrypted

    def _score_embedding_against_templates(
        self,
        probe: np.ndarray,
        decrypted_candidates: List[Tuple[int, str, str, np.ndarray]],
        bbox: Optional[Tuple[int, int, int, int]],
    ) -> FaceMatchResult:
        """Compare a single probe embedding against decrypted templates and apply thresholds."""
        if not decrypted_candidates:
            return FaceMatchResult(
                matched=False,
                status="unrecognized",
                message="No valid biometric templates available for matching.",
                bbox=bbox,
            )

        scores: List[Tuple[float, int, str, str]] = []
        for student_pk, student_code, student_name, ref_vec in decrypted_candidates:
            if ref_vec.shape != probe.shape:
                continue
            cosine_sim = float(np.dot(probe, ref_vec))
            confidence = max(0.0, min(1.0, cosine_sim))
            scores.append((confidence, student_pk, student_code, student_name))

        if not scores:
            return FaceMatchResult(
                matched=False,
                status="unrecognized",
                message="No compatible biometric templates available for matching.",
                bbox=bbox,
            )

        scores.sort(key=lambda item: item[0], reverse=True)
        best_conf, best_pk, best_code, best_name = scores[0]
        second_conf = scores[1][0] if len(scores) > 1 else 0.0
        margin = best_conf - second_conf

        auto_thresh = float(current_app.config.get("FACE_CONFIDENCE_AUTO_THRESHOLD", 0.74))
        review_thresh = float(current_app.config.get("FACE_CONFIDENCE_REVIEW_THRESHOLD", 0.58))

        if best_conf >= auto_thresh and (len(scores) == 1 or margin >= 0.03):
            return FaceMatchResult(
                matched=True,
                status="auto_matched",
                message=f"Recognized {best_name} ({best_code}) with {best_conf:.1%} confidence.",
                student_pk=best_pk,
                student_code=best_code,
                student_name=best_name,
                confidence=round(best_conf, 4),
                bbox=bbox,
            )

        if best_conf >= review_thresh:
            return FaceMatchResult(
                matched=False,
                status="needs_verification",
                message=(
                    f"Uncertain recognition for {best_name} ({best_code}) "
                    f"[{best_conf:.1%}]. Please verify manually."
                ),
                student_pk=best_pk,
                student_code=best_code,
                student_name=best_name,
                confidence=round(best_conf, 4),
                bbox=bbox,
            )

        return FaceMatchResult(
            matched=False,
            status="unrecognized",
            message=f"Face not recognized (best match {best_conf:.1%}). Try better lighting or mark manually.",
            confidence=round(best_conf, 4),
            bbox=bbox,
        )

    def match_frame_against_templates(
        self,
        frame_payload: str | bytes,
        candidates: List[Tuple[int, str, str, bytes, str]],
    ) -> FaceMatchResult:
        """
        Match a single webcam frame against encrypted candidate templates.
        candidates: list of (student_pk, student_code, student_name, encrypted_template, template_hash)
        """
        img = self.decode_image_data(frame_payload)
        detection = self.detect_single_face(img)
        if not detection.ok or detection.embedding is None:
            status = "multiple_faces" if detection.face_count > 1 else "no_face"
            return FaceMatchResult(
                matched=False,
                status=status,
                message=detection.message,
                bbox=detection.bbox,
            )

        if not candidates:
            return FaceMatchResult(
                matched=False,
                status="unrecognized",
                message="No consented face templates registered in this class/section.",
                bbox=detection.bbox,
            )

        decrypted = self._decrypt_candidates(candidates)
        return self._score_embedding_against_templates(detection.embedding, decrypted, detection.bbox)

    def match_multiple_faces_against_templates(
        self,
        frame_payload: str | bytes,
        candidates: List[Tuple[int, str, str, bytes, str]],
        max_faces: int = 12,
    ) -> MultiFaceMatchResult:
        """
        Detect and match multiple faces simultaneously in a single frame.
        Prevents assigning the same student_pk to multiple bounding boxes in one frame.
        """
        img = self.decode_image_data(frame_payload)
        ok, msg, detections = self.detect_multiple_faces(img, max_faces=max_faces)
        if not ok or not detections:
            return MultiFaceMatchResult(
                ok=False,
                status="no_face",
                message=msg,
                face_count=0,
                results=[],
            )

        if not candidates:
            no_tpl_results = [
                FaceMatchResult(
                    matched=False,
                    status="low_quality" if not det.ok else "unrecognized",
                    message=(
                        det.message
                        if not det.ok
                        else "No consented face templates registered in this class/section."
                    ),
                    bbox=det.bbox,
                )
                for det in detections
            ]
            return MultiFaceMatchResult(
                ok=True,
                status="faces_processed",
                message="No consented face templates registered in this class/section.",
                face_count=len(detections),
                results=no_tpl_results,
            )

        decrypted = self._decrypt_candidates(candidates)
        raw_results: List[FaceMatchResult] = []
        for det in detections:
            if not det.ok or det.embedding is None:
                raw_results.append(
                    FaceMatchResult(
                        matched=False,
                        status="low_quality",
                        message=det.message,
                        bbox=det.bbox,
                    )
                )
            else:
                raw_results.append(
                    self._score_embedding_against_templates(det.embedding, decrypted, det.bbox)
                )

        # Ensure a single student_pk cannot be matched twice in the same frame; keep highest confidence
        indexed_claims = [
            (idx, res)
            for idx, res in enumerate(raw_results)
            if res.student_pk is not None and res.status in ("auto_matched", "needs_verification")
        ]
        indexed_claims.sort(
            key=lambda item: (1 if item[1].status == "auto_matched" else 0, item[1].confidence),
            reverse=True,
        )
        claimed_pks: set[int] = set()
        for idx, res in indexed_claims:
            assert res.student_pk is not None
            if res.student_pk in claimed_pks:
                raw_results[idx] = FaceMatchResult(
                    matched=False,
                    status="unrecognized",
                    message="Face conflicted with a stronger match for the same student in this frame.",
                    confidence=res.confidence,
                    bbox=res.bbox,
                )
            else:
                claimed_pks.add(res.student_pk)

        return MultiFaceMatchResult(
            ok=True,
            status="faces_processed",
            message=f"Processed {len(raw_results)} detected face(s).",
            face_count=len(raw_results),
            results=raw_results,
        )


face_service = FaceRecognitionService()

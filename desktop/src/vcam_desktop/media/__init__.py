"""Media decoding, ROI processing pipeline, virtual camera output, and synthetic test source."""

from vcam_desktop.media.decoder import (
    BaseH264Decoder,
    FfmpegSubprocessDecoder,
    PyAvH264Decoder,
    create_decoder,
)
from vcam_desktop.media.pipeline import (
    CropRect,
    LatestFrameBuffer,
    TransformConfig,
    apply_transform,
    compute_crop_pixel_size,
)
from vcam_desktop.media.vcam_output import VirtualCamOutput, detect_available_backends

__all__ = [
    "BaseH264Decoder",
    "CropRect",
    "FfmpegSubprocessDecoder",
    "LatestFrameBuffer",
    "PyAvH264Decoder",
    "TransformConfig",
    "VirtualCamOutput",
    "apply_transform",
    "compute_crop_pixel_size",
    "create_decoder",
    "detect_available_backends",
]

"""Media decoding, decoupled FrameHub, ROI pipeline, virtual camera output, and synthetic source."""

from vcam_desktop.media.decoder import (
    BaseH264Decoder,
    FfmpegSubprocessDecoder,
    PyAvH264Decoder,
    create_decoder,
)
from vcam_desktop.media.frame_hub import DecodeWorker, FrameHub
from vcam_desktop.media.pipeline import (
    CropRect,
    LatestFrameBuffer,
    TransformConfig,
    apply_transform,
    compute_crop_pixel_size,
    convert_rgb_to_vcam_format,
    unrotate_pixel_box,
)
from vcam_desktop.media.vcam_output import VirtualCamOutput, detect_available_backends

__all__ = [
    "BaseH264Decoder",
    "CropRect",
    "DecodeWorker",
    "FfmpegSubprocessDecoder",
    "FrameHub",
    "LatestFrameBuffer",
    "PyAvH264Decoder",
    "TransformConfig",
    "VirtualCamOutput",
    "apply_transform",
    "compute_crop_pixel_size",
    "convert_rgb_to_vcam_format",
    "create_decoder",
    "detect_available_backends",
    "unrotate_pixel_box",
]

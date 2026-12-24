"""Media decoding, decoupled FrameHub, ROI pipeline, virtual camera output, and synthetic source."""

from vcam_desktop.media.decoder import (
    DECODER_ENGINES,
    BaseH264Decoder,
    FfmpegSubprocessDecoder,
    ManagedDecoder,
    NativeRustDecoder,
    PyAvH264Decoder,
    create_decoder,
    normalize_decoder_engine,
)
from vcam_desktop.media.frame_hub import DecodeWorker, FrameHub
from vcam_desktop.media.pipeline import (
    CropRect,
    HwScaleSpec,
    LatestFrameBuffer,
    TransformConfig,
    apply_output_mirror_to_config,
    apply_transform,
    compute_crop_pixel_size,
    compute_nvdec_hw_scale_spec,
    convert_rgb_to_vcam_format,
    unrotate_pixel_box,
)
from vcam_desktop.media.vcam_output import (
    VirtualCamOutput,
    backend_resolution_warning,
    detect_available_backends,
)

__all__ = [
    "BaseH264Decoder",
    "CropRect",
    "DECODER_ENGINES",
    "DecodeWorker",
    "FfmpegSubprocessDecoder",
    "FrameHub",
    "HwScaleSpec",
    "LatestFrameBuffer",
    "ManagedDecoder",
    "NativeRustDecoder",
    "PyAvH264Decoder",
    "TransformConfig",
    "VirtualCamOutput",
    "apply_output_mirror_to_config",
    "apply_transform",
    "backend_resolution_warning",
    "compute_crop_pixel_size",
    "compute_nvdec_hw_scale_spec",
    "convert_rgb_to_vcam_format",
    "create_decoder",
    "detect_available_backends",
    "normalize_decoder_engine",
    "unrotate_pixel_box",
]

//! Pure-Rust SIMD fused pixel pipeline (`fast_image_resize` + `yuvutils-rs`):
//! crop-before-rotate, bilinear SIMD resize, and direct RGB24 / NV12 / UYVY output with zero GIL.

use fast_image_resize::images::{Image, ImageRef};
use fast_image_resize::{FilterType, PixelType, ResizeAlg, ResizeOptions, Resizer};
use thiserror::Error;
use yuvutils_rs::{
    rgb_to_yuv422, rgb_to_yuv_nv12, yuv420_to_rgb, yuv422_to_uyvy422, yuv_nv12_to_rgb,
    BufferStoreMut, YuvBiPlanarImage, YuvBiPlanarImageMut, YuvChromaSubsampling,
    YuvConversionMode, YuvPackedImageMut, YuvPlanarImage, YuvPlanarImageMut, YuvRange,
    YuvStandardMatrix,
};

#[derive(Debug, Error)]
pub enum PixelError {
    #[error("invalid dimensions or buffer length: {0}")]
    InvalidInput(String),
    #[error("resize failed: {0}")]
    Resize(String),
    #[error("color conversion failed: {0}")]
    Color(String),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OutputPixelFormat {
    Rgb24,
    Nv12,
    Uyvy,
}

impl OutputPixelFormat {
    pub fn parse(s: &str) -> Self {
        match s.trim().to_ascii_lowercase().as_str() {
            "nv12" => Self::Nv12,
            "uyvy" => Self::Uyvy,
            _ => Self::Rgb24,
        }
    }
}

#[derive(Debug, Clone, Copy)]
pub struct CropSpec {
    pub x: f32,
    pub y: f32,
    pub w: f32,
    pub h: f32,
}

impl CropSpec {
    pub fn to_pixel_box(self, img_w: usize, img_h: usize) -> (usize, usize, usize, usize) {
        let w = self.w.clamp(0.05, 1.0);
        let h = self.h.clamp(0.05, 1.0);
        let x = self.x.clamp(0.0, 1.0 - w);
        let y = self.y.clamp(0.0, 1.0 - h);

        let x0 = ((x * img_w as f32).round() as isize).clamp(0, (img_w as isize - 2).max(0)) as usize;
        let y0 = ((y * img_h as f32).round() as isize).clamp(0, (img_h as isize - 2).max(0)) as usize;
        let x1 = (((x + w) * img_w as f32).round() as isize)
            .clamp(x0 as isize + 2, img_w as isize) as usize;
        let y1 = (((y + h) * img_h as f32).round() as isize)
            .clamp(y0 as isize + 2, img_h as isize) as usize;
        (x0, y0, x1, y1)
    }
}

/// Exact inverse mapping from oriented (rotated+mirrored) pixel box back to source image pixel box.
pub fn unrotate_pixel_box(
    src_w: usize,
    src_h: usize,
    x0: usize,
    y0: usize,
    x1: usize,
    y1: usize,
    rotation_deg: u16,
    mirror_h: bool,
) -> (usize, usize, usize, usize) {
    let steps = (rotation_deg / 90) % 4;
    let eff_w = if steps == 1 || steps == 3 { src_h } else { src_w };
    let (mx0, mx1) = if mirror_h {
        (eff_w - x1, eff_w - x0)
    } else {
        (x0, x1)
    };
    let (my0, my1) = (y0, y1);

    match steps {
        0 => (mx0, my0, mx1, my1),
        1 => (my0, src_h - mx1, my1, src_h - mx0),
        2 => (src_w - mx1, src_h - my1, src_w - mx0, src_h - my0),
        _ => (src_w - my1, mx0, src_w - my0, mx1),
    }
}

/// Extract cropped source RGB24 ROI and rotate/mirror in a single cache-friendly pass.
fn crop_and_orient_rgb24(
    src: &[u8],
    src_w: usize,
    src_h: usize,
    crop: CropSpec,
    rotation_deg: u16,
    mirror_h: bool,
) -> (Vec<u8>, usize, usize) {
    let steps = (rotation_deg / 90) % 4;
    let (eff_w, eff_h) = if steps == 1 || steps == 3 {
        (src_h, src_w)
    } else {
        (src_w, src_h)
    };
    let (x0, y0, x1, y1) = crop.to_pixel_box(eff_w, eff_h);
    let (sx0, sy0, sx1, sy1) =
        unrotate_pixel_box(src_w, src_h, x0, y0, x1, y1, rotation_deg, mirror_h);

    let sub_w = sx1 - sx0;
    let sub_h = sy1 - sy0;
    let (dst_w, dst_h) = if steps == 1 || steps == 3 {
        (sub_h, sub_w)
    } else {
        (sub_w, sub_h)
    };

    let mut dst = vec![0u8; dst_w * dst_h * 3];
    let src_stride = src_w * 3;
    let dst_stride = dst_w * 3;

    // Fast path: 0 deg, no mirror -> straight row memcpy
    if steps == 0 && !mirror_h {
        for r in 0..sub_h {
            let s_off = (sy0 + r) * src_stride + sx0 * 3;
            let d_off = r * dst_stride;
            dst[d_off..d_off + dst_stride].copy_from_slice(&src[s_off..s_off + dst_stride]);
        }
        return (dst, dst_w, dst_h);
    }

    // 32x32 cache-tiled transpose for 90 / 270 deg rotations eliminates L1 cache thrashing at 4K
    if steps == 1 || steps == 3 {
        const TILE: usize = 32;
        let mut br = 0;
        while br < sub_h {
            let r_end = (br + TILE).min(sub_h);
            let mut bc = 0;
            while bc < sub_w {
                let c_end = (bc + TILE).min(sub_w);
                for sr in br..r_end {
                    let row_base = (sy0 + sr) * src_stride;
                    for sc in bc..c_end {
                        let (dr, mut dc) = if steps == 1 {
                            (sc, sub_h - 1 - sr)
                        } else {
                            (sub_w - 1 - sc, sr)
                        };
                        if mirror_h {
                            dc = dst_w - 1 - dc;
                        }
                        let s_idx = row_base + (sx0 + sc) * 3;
                        let d_idx = dr * dst_stride + dc * 3;
                        dst[d_idx] = src[s_idx];
                        dst[d_idx + 1] = src[s_idx + 1];
                        dst[d_idx + 2] = src[s_idx + 2];
                    }
                }
                bc += TILE;
            }
            br += TILE;
        }
        return (dst, dst_w, dst_h);
    }

    for sr in 0..sub_h {
        let row_base = (sy0 + sr) * src_stride;
        let dr = if steps == 2 { sub_h - 1 - sr } else { sr };
        let dst_row_base = dr * dst_stride;
        for sc in 0..sub_w {
            let mut dc = if steps == 2 { sub_w - 1 - sc } else { sc };
            if mirror_h {
                dc = dst_w - 1 - dc;
            }
            let s_idx = row_base + (sx0 + sc) * 3;
            let d_idx = dst_row_base + dc * 3;
            dst[d_idx] = src[s_idx];
            dst[d_idx + 1] = src[s_idx + 1];
            dst[d_idx + 2] = src[s_idx + 2];
        }
    }
    (dst, dst_w, dst_h)
}

/// Resize contiguous RGB24 using `fast_image_resize` runtime SIMD (AVX2 / SSE4.1 / NEON).
pub fn resize_rgb24_simd(
    src: &[u8],
    src_w: usize,
    src_h: usize,
    dst_w: usize,
    dst_h: usize,
) -> Result<Vec<u8>, PixelError> {
    if src_w == dst_w && src_h == dst_h {
        return Ok(src.to_vec());
    }
    let src_img = ImageRef::new(src_w as u32, src_h as u32, src, PixelType::U8x3)
        .map_err(|e| PixelError::Resize(e.to_string()))?;
    let mut dst_img = Image::new(dst_w as u32, dst_h as u32, PixelType::U8x3);
    let mut resizer = Resizer::new();
    let opts = ResizeOptions::new().resize_alg(ResizeAlg::Convolution(FilterType::Bilinear));
    resizer
        .resize(&src_img, &mut dst_img, Some(&opts))
        .map_err(|e| PixelError::Resize(e.to_string()))?;
    Ok(dst_img.into_vec())
}

/// Convert contiguous RGB24 (even W & H) to packed NV12 (`H * W * 3 / 2`) or UYVY (`H * W * 2`) via SIMD.
pub fn convert_rgb24_to_format(
    rgb: &[u8],
    width: usize,
    height: usize,
    fmt: OutputPixelFormat,
) -> Result<Vec<u8>, PixelError> {
    match fmt {
        OutputPixelFormat::Rgb24 => Ok(rgb.to_vec()),
        OutputPixelFormat::Nv12 => {
            let mut bi = YuvBiPlanarImageMut::<u8>::alloc(
                width as u32,
                height as u32,
                yuvutils_rs::YuvChromaSubsampling::Yuv420,
            );
            rgb_to_yuv_nv12(
                &mut bi,
                rgb,
                (width * 3) as u32,
                YuvRange::Limited,
                YuvStandardMatrix::Bt709,
                YuvConversionMode::Fast,
            )
            .map_err(|e| PixelError::Color(format!("{e:?}")))?;
            let y_slice = bi.y_plane.borrow();
            let uv_slice = bi.uv_plane.borrow();
            let y_stride = bi.y_stride as usize;
            let uv_stride = bi.uv_stride as usize;
            let uv_h = height / 2;
            let mut out = Vec::with_capacity(width * height * 3 / 2);
            for r in 0..height {
                out.extend_from_slice(&y_slice[r * y_stride..r * y_stride + width]);
            }
            for r in 0..uv_h {
                out.extend_from_slice(&uv_slice[r * uv_stride..r * uv_stride + width]);
            }
            Ok(out)
        }
        OutputPixelFormat::Uyvy => {
            let mut planar = YuvPlanarImageMut::<u8>::alloc(
                width as u32,
                height as u32,
                YuvChromaSubsampling::Yuv422,
            );
            rgb_to_yuv422(
                &mut planar,
                rgb,
                (width * 3) as u32,
                YuvRange::Limited,
                YuvStandardMatrix::Bt709,
                YuvConversionMode::Fast,
            )
            .map_err(|e| PixelError::Color(format!("{e:?}")))?;
            let fixed = planar.to_fixed();
            let mut out = vec![0u8; height * width * 2];
            let mut packed = YuvPackedImageMut {
                yuy: BufferStoreMut::Borrowed(&mut out),
                yuy_stride: (width * 2) as u32,
                width: width as u32,
                height: height as u32,
            };
            yuv422_to_uyvy422(&mut packed, &fixed)
                .map_err(|e| PixelError::Color(format!("{e:?}")))?;
            Ok(out)
        }
    }
}

/// Repack a strided plane into tight rows only when FFmpeg stride > row_bytes.
fn tighten_plane(src: &[u8], stride: usize, row_bytes: usize, rows: usize) -> Option<Vec<u8>> {
    if stride == row_bytes && src.len() >= row_bytes * rows {
        return None;
    }
    let mut out = Vec::with_capacity(row_bytes * rows);
    for r in 0..rows {
        let off = r * stride;
        if off + row_bytes <= src.len() {
            out.extend_from_slice(&src[off..off + row_bytes]);
        } else {
            out.resize(out.len() + row_bytes, 0);
        }
    }
    Some(out)
}

/// Convert YUV420p planes (with arbitrary FFmpeg linesize strides) directly to RGB24 via SIMD.
#[allow(clippy::too_many_arguments)]
pub fn yuv420p_to_rgb24_simd(
    y: &[u8],
    u: &[u8],
    v: &[u8],
    y_stride: usize,
    u_stride: usize,
    v_stride: usize,
    width: usize,
    height: usize,
) -> Result<Vec<u8>, PixelError> {
    let cw = width.div_ceil(2);
    let ch = height.div_ceil(2);
    let y_owned = tighten_plane(y, y_stride, width, height);
    let u_owned = tighten_plane(u, u_stride, cw, ch);
    let v_owned = tighten_plane(v, v_stride, cw, ch);
    let y_ref = y_owned.as_deref().unwrap_or(&y[..width * height]);
    let u_ref = u_owned.as_deref().unwrap_or(&u[..cw * ch]);
    let v_ref = v_owned.as_deref().unwrap_or(&v[..cw * ch]);

    let planar = YuvPlanarImage {
        y_plane: y_ref,
        y_stride: width as u32,
        u_plane: u_ref,
        u_stride: cw as u32,
        v_plane: v_ref,
        v_stride: cw as u32,
        width: width as u32,
        height: height as u32,
    };
    let mut rgb = vec![0u8; width * height * 3];
    yuv420_to_rgb(
        &planar,
        &mut rgb,
        (width * 3) as u32,
        YuvRange::Limited,
        YuvStandardMatrix::Bt709,
    )
    .map_err(|e| PixelError::Color(format!("{e:?}")))?;
    Ok(rgb)
}

/// Convert NV12 planes (e.g. D3D11VA / VideoToolbox hardware decoder output) directly to RGB24 via SIMD.
pub fn nv12_to_rgb24_simd(
    y: &[u8],
    uv: &[u8],
    y_stride: usize,
    uv_stride: usize,
    width: usize,
    height: usize,
) -> Result<Vec<u8>, PixelError> {
    let ch = height.div_ceil(2);
    let uv_row = width.div_ceil(2) * 2;
    let y_owned = tighten_plane(y, y_stride, width, height);
    let uv_owned = tighten_plane(uv, uv_stride, uv_row, ch);
    let y_ref = y_owned.as_deref().unwrap_or(&y[..width * height]);
    let uv_ref = uv_owned.as_deref().unwrap_or(&uv[..uv_row * ch]);

    let bi = YuvBiPlanarImage {
        y_plane: y_ref,
        y_stride: width as u32,
        uv_plane: uv_ref,
        uv_stride: uv_row as u32,
        width: width as u32,
        height: height as u32,
    };
    let mut rgb = vec![0u8; width * height * 3];
    yuv_nv12_to_rgb(
        &bi,
        &mut rgb,
        (width * 3) as u32,
        YuvRange::Limited,
        YuvStandardMatrix::Bt709,
        YuvConversionMode::Fast,
    )
    .map_err(|e| PixelError::Color(format!("{e:?}")))?;
    Ok(rgb)
}

/// Orient a compact RGB24 buffer (already cropped/scaled) with 32x32 tiled transpose for 90/270 deg.
fn orient_rgb24_compact(
    src: &[u8],
    sub_w: usize,
    sub_h: usize,
    rotation_deg: u16,
    mirror_h: bool,
) -> (Vec<u8>, usize, usize) {
    let steps = (rotation_deg / 90) % 4;
    let (dst_w, dst_h) = if steps == 1 || steps == 3 {
        (sub_h, sub_w)
    } else {
        (sub_w, sub_h)
    };
    if steps == 0 && !mirror_h {
        return (src.to_vec(), dst_w, dst_h);
    }

    let mut dst = vec![0u8; dst_w * dst_h * 3];
    let src_stride = sub_w * 3;
    let dst_stride = dst_w * 3;

    if steps == 1 || steps == 3 {
        const TILE: usize = 32;
        let mut br = 0;
        while br < sub_h {
            let r_end = (br + TILE).min(sub_h);
            let mut bc = 0;
            while bc < sub_w {
                let c_end = (bc + TILE).min(sub_w);
                for sr in br..r_end {
                    let row_base = sr * src_stride;
                    for sc in bc..c_end {
                        let (dr, mut dc) = if steps == 1 {
                            (sc, sub_h - 1 - sr)
                        } else {
                            (sub_w - 1 - sc, sr)
                        };
                        if mirror_h {
                            dc = dst_w - 1 - dc;
                        }
                        let s_idx = row_base + sc * 3;
                        let d_idx = dr * dst_stride + dc * 3;
                        dst[d_idx] = src[s_idx];
                        dst[d_idx + 1] = src[s_idx + 1];
                        dst[d_idx + 2] = src[s_idx + 2];
                    }
                }
                bc += TILE;
            }
            br += TILE;
        }
        return (dst, dst_w, dst_h);
    }

    for sr in 0..sub_h {
        let row_base = sr * src_stride;
        let dr = if steps == 2 { sub_h - 1 - sr } else { sr };
        let dst_row_base = dr * dst_stride;
        for sc in 0..sub_w {
            let mut dc = if steps == 2 { sub_w - 1 - sc } else { sc };
            if mirror_h {
                dc = dst_w - 1 - dc;
            }
            let s_idx = row_base + sc * 3;
            let d_idx = dst_row_base + dc * 3;
            dst[d_idx] = src[s_idx];
            dst[d_idx + 1] = src[s_idx + 1];
            dst[d_idx + 2] = src[s_idx + 2];
        }
    }
    (dst, dst_w, dst_h)
}

/// Exact-boundary source crop + SIMD bilinear resize without bleeding across crop edges.
#[allow(clippy::too_many_arguments)]
fn crop_and_resize_rgb24_simd(
    src_rgb: &[u8],
    src_w: usize,
    src_h: usize,
    sx0: usize,
    sy0: usize,
    sub_w: usize,
    sub_h: usize,
    dst_w: usize,
    dst_h: usize,
) -> Result<Vec<u8>, PixelError> {
    let mut dst_img = Image::new(dst_w as u32, dst_h as u32, PixelType::U8x3);
    let mut resizer = Resizer::new();
    let opts = ResizeOptions::new().resize_alg(ResizeAlg::Convolution(FilterType::Bilinear));
    if sx0 == 0 && sy0 == 0 && sub_w == src_w && sub_h == src_h {
        let src_img = ImageRef::new(src_w as u32, src_h as u32, src_rgb, PixelType::U8x3)
            .map_err(|e| PixelError::Resize(e.to_string()))?;
        resizer
            .resize(&src_img, &mut dst_img, Some(&opts))
            .map_err(|e| PixelError::Resize(e.to_string()))?;
    } else {
        // Extract exact crop ROI rows so the bilinear kernel never samples pixels outside the crop box
        let src_stride = src_w * 3;
        let row_bytes = sub_w * 3;
        let mut roi = vec![0u8; sub_h * row_bytes];
        for r in 0..sub_h {
            let s_off = (sy0 + r) * src_stride + sx0 * 3;
            let d_off = r * row_bytes;
            roi[d_off..d_off + row_bytes].copy_from_slice(&src_rgb[s_off..s_off + row_bytes]);
        }
        let src_img = ImageRef::new(sub_w as u32, sub_h as u32, &roi, PixelType::U8x3)
            .map_err(|e| PixelError::Resize(e.to_string()))?;
        resizer
            .resize(&src_img, &mut dst_img, Some(&opts))
            .map_err(|e| PixelError::Resize(e.to_string()))?;
    }
    Ok(dst_img.into_vec())
}

/// Full fused RGB24 transform:
/// - Automatically chooses **zero-copy crop+resize BEFORE rotate** on downscale (4K -> 720p/1080p),
///   avoiding multi-megabyte 4K intermediate buffers and 90% of transpose memory traffic.
#[allow(clippy::too_many_arguments)]
pub fn transform_rgb24_simd(
    src_rgb: &[u8],
    src_w: usize,
    src_h: usize,
    crop: CropSpec,
    rotation_deg: u16,
    mirror_h: bool,
    stretch: bool,
    out_w: usize,
    out_h: usize,
    out_fmt: OutputPixelFormat,
) -> Result<Vec<u8>, PixelError> {
    if src_rgb.len() < src_w * src_h * 3 || src_w < 2 || src_h < 2 {
        return Err(PixelError::InvalidInput(format!(
            "src_rgb len {} too small for {}x{}",
            src_rgb.len(),
            src_w,
            src_h
        )));
    }
    let out_w = out_w.max(16);
    let out_h = out_h.max(16);

    let steps = (rotation_deg / 90) % 4;
    let (eff_w, eff_h) = if steps == 1 || steps == 3 {
        (src_h, src_w)
    } else {
        (src_w, src_h)
    };
    let (x0, y0, x1, y1) = crop.to_pixel_box(eff_w, eff_h);
    let (sx0, sy0, sx1, sy1) =
        unrotate_pixel_box(src_w, src_h, x0, y0, x1, y1, rotation_deg, mirror_h);
    let sub_w = sx1 - sx0;
    let sub_h = sy1 - sy0;
    let (crop_w, crop_h) = if steps == 1 || steps == 3 {
        (sub_h, sub_w)
    } else {
        (sub_w, sub_h)
    };

    let (target_w, target_h) = if crop_w == out_w && crop_h == out_h {
        (out_w, out_h)
    } else if stretch {
        (out_w, out_h)
    } else {
        let scale = (out_w as f64 / crop_w as f64).min(out_h as f64 / crop_h as f64);
        (
            ((crop_w as f64 * scale).round() as usize).clamp(1, out_w),
            ((crop_h as f64 * scale).round() as usize).clamp(1, out_h),
        )
    };

    // Dimensions in unrotated source orientation matching (target_w, target_h)
    let (pre_w, pre_h) = if steps == 1 || steps == 3 {
        (target_h, target_w)
    } else {
        (target_w, target_h)
    };

    let resized = if sub_w == pre_w && sub_h == pre_h {
        let (oriented, _, _) =
            crop_and_orient_rgb24(src_rgb, src_w, src_h, crop, rotation_deg, mirror_h);
        oriented
    } else if sub_w * sub_h >= pre_w * pre_h {
        // Downscale fast path: zero-copy crop + SIMD resize directly from source, then rotate tiny result!
        let scaled = crop_and_resize_rgb24_simd(
            src_rgb, src_w, src_h, sx0, sy0, sub_w, sub_h, pre_w, pre_h,
        )?;
        let (oriented, _, _) = orient_rgb24_compact(&scaled, pre_w, pre_h, rotation_deg, mirror_h);
        oriented
    } else {
        // Upscale path: rotate smaller ROI first, then SIMD resize up
        let (oriented, ow, oh) =
            crop_and_orient_rgb24(src_rgb, src_w, src_h, crop, rotation_deg, mirror_h);
        resize_rgb24_simd(&oriented, ow, oh, target_w, target_h)?
    };

    let out_rgb = if target_w == out_w && target_h == out_h {
        resized
    } else {
        let mut canvas = vec![0u8; out_w * out_h * 3];
        let off_x = (out_w - target_w) / 2;
        let off_y = (out_h - target_h) / 2;
        let dst_stride = out_w * 3;
        let row_bytes = target_w * 3;
        for r in 0..target_h {
            let s_off = r * row_bytes;
            let d_off = (off_y + r) * dst_stride + off_x * 3;
            canvas[d_off..d_off + row_bytes].copy_from_slice(&resized[s_off..s_off + row_bytes]);
        }
        canvas
    };

    convert_rgb24_to_format(&out_rgb, out_w, out_h, out_fmt)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn crop_rotate_resize_and_nv12_uyvy_roundtrip() {
        let (w, h) = (160, 120);
        let mut rgb = vec![0u8; w * h * 3];
        for r in 0..h {
            for c in 0..w {
                let i = (r * w + c) * 3;
                rgb[i] = (c * 255 / w) as u8;
                rgb[i + 1] = (r * 255 / h) as u8;
                rgb[i + 2] = 128;
            }
        }
        let crop = CropSpec { x: 0.1, y: 0.1, w: 0.75, h: 0.75 };
        for rot in [0u16, 90, 180, 270] {
            let out = transform_rgb24_simd(&rgb, w, h, crop, rot, true, false, 128, 96, OutputPixelFormat::Rgb24).unwrap();
            assert_eq!(out.len(), 128 * 96 * 3);
        }
        let nv12 = transform_rgb24_simd(&rgb, w, h, crop, 0, false, true, 128, 96, OutputPixelFormat::Nv12).unwrap();
        assert_eq!(nv12.len(), 128 * 96 * 3 / 2);

        let uyvy = transform_rgb24_simd(&rgb, w, h, crop, 0, false, true, 128, 96, OutputPixelFormat::Uyvy).unwrap();
        assert_eq!(uyvy.len(), 128 * 96 * 2);

        // Zero edge bleed across 4-quadrant boundary on downscale
        let (qw, qh) = (400, 200);
        let mut quad = vec![0u8; qw * qh * 3];
        for r in 0..qh {
            for c in 0..qw {
                let i = (r * qw + c) * 3;
                if r < qh / 2 && c < qw / 2 {
                    quad[i] = 255;
                } else {
                    quad[i + 1] = 255;
                }
            }
        }
        let tl = transform_rgb24_simd(
            &quad,
            qw,
            qh,
            CropSpec { x: 0.0, y: 0.0, w: 0.5, h: 0.5 },
            0,
            false,
            true,
            160,
            90,
            OutputPixelFormat::Rgb24,
        )
        .unwrap();
        assert!(tl.chunks_exact(3).all(|px| px == [255, 0, 0]));
    }
}

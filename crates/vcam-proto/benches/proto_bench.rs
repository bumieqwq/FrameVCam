use criterion::{black_box, criterion_group, criterion_main, Criterion, Throughput};
use vcam_proto::framing::{encode_rotation_flags, pack_frame, FrameParser, MsgType};
use vcam_proto::mpegts::RawVideoTsMuxer;
use vcam_proto::pixel::{transform_nv12_simd, transform_rgb24_simd, CropSpec, OutputPixelFormat};
use vcam_proto::udp::{fragment_udp_frame, RsFecBlock, UdpMediaAssembler};

fn bench_framing_and_udp(c: &mut Criterion) {
    let payload = vec![0xA5u8; 64 * 1024];
    let frame = pack_frame(MsgType::VideoFrame, &payload, encode_rotation_flags(0, true)).unwrap();
    let stream: Vec<u8> = (0..16).flat_map(|_| frame.iter().copied()).collect();

    let mut group = c.benchmark_group("vcam_proto_transport");
    group.throughput(Throughput::Bytes(stream.len() as u64));
    group.bench_function("tcp_frame_parser_1mb", |b| {
        let mut parser = FrameParser::default();
        b.iter(|| {
            for chunk in stream.chunks(16_384) {
                black_box(parser.feed(black_box(chunk)));
            }
        });
    });

    let frags = fragment_udp_frame(7, 1, encode_rotation_flags(0, true), &payload, 1180);
    group.throughput(Throughput::Bytes(payload.len() as u64));
    group.bench_function("udp_reassemble_64kb", |b| {
        let mut asm = UdpMediaAssembler::new(0.06, 0.4);
        let mut seq = 1u32;
        b.iter(|| {
            asm.reset(7);
            for f in &frags {
                black_box(asm.feed_raw(black_box(f), seq as f64));
            }
            seq = seq.wrapping_add(1);
        });
    });

    let (shard_sz, orig_len, data, parity) = RsFecBlock::encode(&payload, 1180, 0.15).unwrap();
    group.bench_function("rs_fec_simd_encode_64kb_15pct", |b| {
        b.iter(|| black_box(RsFecBlock::encode(black_box(&payload), 1180, 0.15).unwrap()));
    });
    group.bench_function("rs_fec_simd_recover_64kb_10pct_loss", |b| {
        let drop_cnt = (data.len() / 10).max(1);
        let orig: Vec<(usize, &[u8])> = data.iter().enumerate().skip(drop_cnt).map(|(i, s)| (i, s.as_slice())).collect();
        let par: Vec<(usize, &[u8])> = parity.iter().enumerate().map(|(i, s)| (i, s.as_slice())).collect();
        b.iter(|| {
            black_box(
                RsFecBlock::decode(data.len(), parity.len(), shard_sz, orig_len, &orig, &par).unwrap(),
            )
        });
    });

    let sps = [0u8, 0, 0, 1, 0x67, 0x42, 0x00, 0x1F];
    group.bench_function("mpegts_mux_64kb_hevc", |b| {
        let mut muxer = RawVideoTsMuxer::new("hevc");
        b.iter(|| black_box(muxer.mux_access_unit(black_box(&payload), true, &sps, Some(90_000))));
    });
    group.finish();
}

fn bench_pixel_simd(c: &mut Criterion) {
    let mut group = c.benchmark_group("vcam_pixel_simd");
    for (label, w, h) in [("1080p", 1920usize, 1080usize), ("4k", 3840usize, 2160usize)] {
        let src = vec![0x77u8; w * h * 3];
        let crop = CropSpec { x: 0.1, y: 0.1, w: 0.75, h: 0.75 };
        group.throughput(Throughput::Bytes((w * h * 3) as u64));
        group.bench_function(format!("crop_rot90_resize_720p_rgb_{label}"), |b| {
            b.iter(|| {
                black_box(
                    transform_rgb24_simd(
                        black_box(&src),
                        w,
                        h,
                        crop,
                        90,
                        true,
                        false,
                        1280,
                        720,
                        OutputPixelFormat::Rgb24,
                    )
                    .unwrap(),
                )
            });
        });
        group.bench_function(format!("crop_rot90_resize_720p_nv12_{label}"), |b| {
            b.iter(|| {
                black_box(
                    transform_rgb24_simd(
                        black_box(&src),
                        w,
                        h,
                        crop,
                        90,
                        true,
                        false,
                        1280,
                        720,
                        OutputPixelFormat::Nv12,
                    )
                    .unwrap(),
                )
            });
        });
        let y_plane = vec![120u8; w * h];
        let uv_plane = vec![128u8; w * h / 2];
        group.throughput(Throughput::Bytes((w * h * 3 / 2) as u64));
        group.bench_function(format!("direct_nv12_rot90_720p_nv12_{label}"), |b| {
            b.iter(|| {
                black_box(
                    transform_nv12_simd(
                        black_box(&y_plane),
                        black_box(&uv_plane),
                        w,
                        w,
                        w,
                        h,
                        crop,
                        90,
                        true,
                        false,
                        1280,
                        720,
                        OutputPixelFormat::Nv12,
                    )
                    .unwrap(),
                )
            });
        });
        group.bench_function(format!("direct_nv12_rot90_720p_rgb_{label}"), |b| {
            b.iter(|| {
                black_box(
                    transform_nv12_simd(
                        black_box(&y_plane),
                        black_box(&uv_plane),
                        w,
                        w,
                        w,
                        h,
                        crop,
                        90,
                        true,
                        false,
                        1280,
                        720,
                        OutputPixelFormat::Rgb24,
                    )
                    .unwrap(),
                )
            });
        });
    }
    group.finish();
}

criterion_group!(benches, bench_framing_and_udp, bench_pixel_simd);
criterion_main!(benches);

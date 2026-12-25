//! Configure Windows COM `.def` module-definition export files for `vcam-vcam-dshow`.
//!
//! Critical for 32-bit WOW64 (`i686-pc-windows-msvc`): `extern "system"` (`stdcall`) decorates
//! exports as `_DllRegisterServer@0` unless explicitly exported undecorated via `/DEF:`.
//! Marking standard COM entry points `PRIVATE` also eliminates MSVC `LNK4104` warnings.

use std::env;
use std::path::PathBuf;

fn main() {
    let target_os = env::var("CARGO_CFG_TARGET_OS").unwrap_or_default();
    let target_env = env::var("CARGO_CFG_TARGET_ENV").unwrap_or_default();
    let target_arch = env::var("CARGO_CFG_TARGET_ARCH").unwrap_or_default();

    println!("cargo:rerun-if-changed=vcam_virtualcam_x86.def");
    println!("cargo:rerun-if-changed=vcam_virtualcam_x64.def");

    if target_os == "windows" && target_env == "msvc" {
        let manifest_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").unwrap());
        let def_file = if target_arch == "x86" {
            manifest_dir.join("vcam_virtualcam_x86.def")
        } else {
            manifest_dir.join("vcam_virtualcam_x64.def")
        };
        println!("cargo:rustc-cdylib-link-arg=/DEF:{}", def_file.display());
    }
}

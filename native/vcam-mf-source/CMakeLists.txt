cmake_minimum_required(VERSION 3.20)
project(vcam_mf_source LANGUAGES CXX)

if(NOT WIN32)
    message(STATUS "vcam_mf_source is Windows-only; skipping.")
    return()
endif()

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")

add_library(vcam_mf_source64 SHARED
    src/dllmain.cpp
    src/activator.cpp
    src/media_source.cpp
    src/media_stream.cpp
    vcam_mf_source64.def
)

target_include_directories(vcam_mf_source64 PRIVATE src)
target_compile_definitions(vcam_mf_source64 PRIVATE
    UNICODE
    _UNICODE
    WIN32_LEAN_AND_MEAN
    NOMINMAX
    NTDDI_VERSION=0x0A00000B
    _WIN32_WINNT=0x0A00
)
target_compile_options(vcam_mf_source64 PRIVATE /W4 /EHsc /utf-8)
target_link_libraries(vcam_mf_source64 PRIVATE
    mfplat
    mfuuid
    ole32
    oleaut32
    advapi32
    d3d11
    dxgi
    shlwapi
)

add_executable(vcam_mf_ctl
    src/mf_ctl.cpp
)
target_include_directories(vcam_mf_ctl PRIVATE src)
target_compile_definitions(vcam_mf_ctl PRIVATE
    UNICODE
    _UNICODE
    WIN32_LEAN_AND_MEAN
    NOMINMAX
    NTDDI_VERSION=0x0A00000B
    _WIN32_WINNT=0x0A00
)
target_compile_options(vcam_mf_ctl PRIVATE /W4 /EHsc /utf-8)
target_link_libraries(vcam_mf_ctl PRIVATE
    mf
    mfplat
    mfuuid
    ole32
    oleaut32
    advapi32
)

add_executable(vcam_mf_inproc_probe
    src/inproc_probe.cpp
)
target_include_directories(vcam_mf_inproc_probe PRIVATE src)
target_compile_definitions(vcam_mf_inproc_probe PRIVATE
    UNICODE
    _UNICODE
    WIN32_LEAN_AND_MEAN
    NOMINMAX
    NTDDI_VERSION=0x0A00000B
    _WIN32_WINNT=0x0A00
)
target_compile_options(vcam_mf_inproc_probe PRIVATE /W4 /EHsc /utf-8)
target_link_libraries(vcam_mf_inproc_probe PRIVATE
    mf
    mfplat
    mfuuid
    ole32
    oleaut32
)
add_dependencies(vcam_mf_inproc_probe vcam_mf_source64)

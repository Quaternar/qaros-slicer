cmake_minimum_required(VERSION 3.20)
project(QarosParaViewBridge VERSION 0.7.1 LANGUAGES CXX)

if(NOT WIN32 OR NOT CMAKE_SIZEOF_VOID_P EQUAL 8)
  message(FATAL_ERROR "The ParaView host bridge requires Windows x64")
endif()

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
get_filename_component(QARVTK_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/../../.." ABSOLUTE)
set(bridge_headers "${CMAKE_CURRENT_SOURCE_DIR}/include" "${QARVTK_ROOT}/include")
set(bridge_apps "${CMAKE_CURRENT_SOURCE_DIR}/apps" "${QARVTK_ROOT}/apps")
set(QAROS_SDK_ROOT "" CACHE PATH "Matching QAROS installation with include/qar_streaming.h and bin/")
set(QAR_QT_SOURCE "${QARVTK_ROOT}/external/qaros-qt" CACHE PATH "Path to the qaros-qt submodule")
set(sdk_header "${QAROS_SDK_ROOT}/include/qar_streaming.h")
if(NOT EXISTS "${sdk_header}")
  message(FATAL_ERROR "Set QAROS_SDK_ROOT to the complete QAROS installation")
endif()
file(SHA256 "${sdk_header}" host_sdk_sha)
if(NOT host_sdk_sha STREQUAL "231b63f8bd59e126ae199223e31c5efabf36eefbca36cd4ab5fb375991837a77")
  message(FATAL_ERROR "Expected the QAROS 0.10.0-rc.4.16+793871a8 SDK header, found ${host_sdk_sha}")
endif()

add_library(qarvtk_core "${QARVTK_ROOT}/src/math.cpp" "${QARVTK_ROOT}/src/layout.cpp"
  "${QARVTK_ROOT}/src/shutdown.cpp")
target_include_directories(qarvtk_core PUBLIC ${bridge_headers})
if(MSVC)
  target_compile_options(qarvtk_core PRIVATE /W4)
endif()

add_library(qarvtk-host SHARED
  src/host_bridge.cpp src/host_panels.cpp "${QARVTK_ROOT}/src/gl_copy.cpp"
  "${QARVTK_ROOT}/src/host_gl.cpp" "${QARVTK_ROOT}/src/gl_composite.cpp")
set_target_properties(qarvtk-host PROPERTIES OUTPUT_NAME qarvtk-paraview-host-r7)
target_include_directories(qarvtk-host PRIVATE ${bridge_headers} ${bridge_apps} "${QAROS_SDK_ROOT}/include")
target_compile_definitions(qarvtk-host PRIVATE
  QARVTK_HOST_GL QARVTK_HOST_EXPORTS QAR_ENABLE_OPENGL QAR_ENABLE_DYNAMIC_LOADING
  NOMINMAX WIN32_LEAN_AND_MEAN QARVTK_HOST_SDK_HASH="${host_sdk_sha}"
  QARVTK_SPLIT_OPENGL_PARAMS=1 QARVTK_HOST_ONBOARDING_API=1
  QARVTK_HOST_PEER_PRESENCE=1 QARVTK_HOST_DEVICE_SELECTION=1 QARVTK_HOST_PANEL_INPUT=1)
target_link_libraries(qarvtk-host PRIVATE qarvtk_core opengl32 gdi32 user32)

find_package(Qt5 5.15.2 EXACT REQUIRED COMPONENTS Core Gui Widgets)
set(QAR_QT_MAJOR 5 CACHE STRING "ParaView 5.12.1 Qt major")
set(QAR_QT_STREAMING_WITH_QAROS OFF CACHE BOOL "Use the shared host transport")
add_subdirectory("${QAR_QT_SOURCE}" qaros-qt EXCLUDE_FROM_ALL)
add_library(qarvtk-paraview-controls SHARED src/qt_slice_controls.cpp)
target_include_directories(qarvtk-paraview-controls PRIVATE ${bridge_headers})
target_compile_definitions(qarvtk-paraview-controls PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN)
target_link_libraries(qarvtk-paraview-controls PRIVATE qarvtk-host qar_qt_streaming::qar_qt_streaming)

include(CTest)
if(BUILD_TESTING)
  find_package(Threads REQUIRED)
  function(bridge_test name source)
    if(NOT EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/${source}")
      set(source "${QARVTK_ROOT}/${source}")
    endif()
    add_executable(qarvtk-${name}-test ${source} ${ARGN})
    target_include_directories(qarvtk-${name}-test PRIVATE ${bridge_headers} ${bridge_apps} "${QAROS_SDK_ROOT}/include")
    target_link_libraries(qarvtk-${name}-test PRIVATE qarvtk_core Threads::Threads)
    add_test(NAME ${name} COMMAND qarvtk-${name}-test)
    set_tests_properties(${name} PROPERTIES TIMEOUT 30)
  endfunction()

  bridge_test(core tests/test_core.cpp)
  foreach(name host-frame-lease host-frame-pacer host-stream-scheduler
               host-render-queue host-live-selection host-stream-startup
               host-config host-hub host-panel-config legacy-peer legacy-frame-wait)
    string(REPLACE "-" "_" stem "${name}")
    bridge_test(${name} tests/test_${stem}.cpp)
  endforeach()
  foreach(name host-config host-hub host-panel-config legacy-peer legacy-frame-wait)
    target_compile_definitions(qarvtk-${name}-test PRIVATE QAR_ENABLE_DYNAMIC_LOADING)
  endforeach()
  target_compile_definitions(qarvtk-host-hub-test PRIVATE QARVTK_HOST_PEER_PRESENCE=1)
  target_compile_definitions(qarvtk-host-panel-config-test PRIVATE QARVTK_HOST_ONBOARDING_API=1)

  bridge_test(host-gpu-copy tests/test_host_gpu_copy.cpp "${QARVTK_ROOT}/src/gl_copy.cpp" "${QARVTK_ROOT}/src/host_gl.cpp")
  target_compile_definitions(qarvtk-host-gpu-copy-test PRIVATE QARVTK_HOST_GL NOMINMAX WIN32_LEAN_AND_MEAN)
  target_link_libraries(qarvtk-host-gpu-copy-test PRIVATE opengl32 gdi32 user32)

  bridge_test(wgl-callbacks tests/test_wgl_callbacks.cpp)
  target_compile_definitions(qarvtk-wgl-callbacks-test PRIVATE
    QAR_ENABLE_DYNAMIC_LOADING QAR_ENABLE_OPENGL QARVTK_SPLIT_OPENGL_PARAMS=1)
  target_link_libraries(qarvtk-wgl-callbacks-test PRIVATE opengl32 gdi32 user32)
  set_tests_properties(host-gpu-copy wgl-callbacks PROPERTIES LABELS gpu)
  set_tests_properties(host-gpu-copy PROPERTIES SKIP_RETURN_CODE 77)

  if(EXISTS "${QAROS_SDK_ROOT}/bin/qar-streaming-c.dll")
    add_executable(qarvtk-sdk-load-smoke "${QARVTK_ROOT}/tests/sdk_load_smoke.cpp")
    target_include_directories(qarvtk-sdk-load-smoke PRIVATE "${QAROS_SDK_ROOT}/include")
    target_compile_definitions(qarvtk-sdk-load-smoke PRIVATE
      QAR_ENABLE_OPENGL QAR_ENABLE_DYNAMIC_LOADING NOMINMAX WIN32_LEAN_AND_MEAN)
    add_test(NAME installed-sdk-load COMMAND qarvtk-sdk-load-smoke "${QAROS_SDK_ROOT}/bin/qar-streaming-c.dll")
    set_tests_properties(installed-sdk-load PROPERTIES TIMEOUT 30)
  endif()

  find_package(Python3 COMPONENTS Interpreter)
  if(Python3_Interpreter_FOUND)
    add_test(NAME host-abi COMMAND "${Python3_EXECUTABLE}"
      "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_host_abi.py" $<TARGET_FILE:qarvtk-host> "${host_sdk_sha}")
  endif()
endif()

include(FetchContent)

if(POLICY CMP0135)
    cmake_policy(SET CMP0135 NEW)
endif()

FetchContent_Declare(picohttpparser
    URL https://codeload.github.com/h2o/picohttpparser/tar.gz/dd573d8fa9264c646a400e96ce9f07dea6f156e4
    URL_HASH SHA256=242e0de712cbaf326a507028101916ab8310b34fd4eef112339c71fcbb02a753
    TLS_VERIFY ON
    DOWNLOAD_NO_PROGRESS ON
    TIMEOUT 120)
FetchContent_Declare(tree_sitter
    URL https://codeload.github.com/tree-sitter/tree-sitter/tar.gz/refs/tags/v0.25.10
    URL_HASH SHA256=ad5040537537012b16ef6e1210a572b927c7cdc2b99d1ee88d44a7dcdc3ff44c
    TLS_VERIFY ON
    DOWNLOAD_NO_PROGRESS ON
    TIMEOUT 120)
FetchContent_Declare(tree_sitter_bash
    URL https://codeload.github.com/tree-sitter/tree-sitter-bash/tar.gz/refs/tags/v0.25.1
    URL_HASH SHA256=2e785a761225b6c433410ef9c7b63cfb0a4e83a35a19e0f2aec140b42c06b52d
    TLS_VERIFY ON
    DOWNLOAD_NO_PROGRESS ON
    TIMEOUT 120)

# 只获取源文件，编译参数和静态链接由项目自己的目标定义。
foreach(dependency picohttpparser tree_sitter tree_sitter_bash)
    FetchContent_GetProperties(${dependency})
    if(NOT ${dependency}_POPULATED)
        FetchContent_Populate(${dependency})
    endif()
endforeach()

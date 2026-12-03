project('angle', 'c')

# 옵션 가져오기
target_platform = get_option('platform')
message('Target platform: ' + target_platform)
target_arch = get_option('arch')
if target_arch == 'any'
	target_arch = 'x64'
endif
if target_platform == 'windows_universal'
	# UWP folders: x64, x86, ARM64 (ARM32 is not built)
	if target_arch == 'arm64'
		target_arch = 'ARM64'
	elif target_arch not in ['x64', 'x86']
		error('angle: unsupported arch "' + target_arch + '" for windows_universal (use x64, x86, arm64 or any)')
	endif
elif target_arch == 'arm64'
	target_arch = 'ARM64'
endif
buildtype = get_option('buildtype')

target_dir_name = ''
if target_platform == 'windows'
	target_dir_name = 'Win32'
else
	target_dir_name = 'UWP'
endif

build_type_directory_string = 'Release'
if buildtype == 'debug'
    build_type_directory_string = 'Debug'
endif

lib_path = './lib/@0@_Lib/@1@_@2@/'.format(target_dir_name, build_type_directory_string, target_arch)

dlls = [lib_path + 'libEGL.dll', lib_path + 'libGLESv2.dll', lib_path + 'd3dcompiler_47.dll']


angle_dep = declare_dependency(
    include_directories: include_directories('./include'),
    link_args: [ \
		'-L' + meson.current_source_dir() + '/' + lib_path + '/lib/',  \
		'-llibEGL.dll', \
		'-llibGLESv2.dll' \
	]
    #sources: [lib_path + 'lib/libEGL.dll.lib', lib_path + 'lib/libGLESv2.dll.lib' ]
)
install_data(dlls, install_dir: get_option('bindir'))
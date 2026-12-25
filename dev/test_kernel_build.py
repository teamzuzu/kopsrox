#!/usr/bin/env python3

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory


def write_shell(path, commands):
    path.write_text('#!/bin/bash\nset -euo pipefail\n' + commands)
    path.chmod(0o755)


def check_kernel_build(root, custom_root):
    dev = Path(__file__).resolve().parent
    wrapper = dev / 'build-kopsrox-kernel.sh'
    work = root / 'work'
    install_dir = root / 'installed'
    checkout = root / 'checkout'
    fixture = root / 'upstream'
    bin_dir = root / 'bin'
    for directory in (install_dir, checkout / 'dev', checkout / 'lib/scripts',
                      fixture / 'kernel', fixture / 'tools/lib', bin_dir):
        directory.mkdir(parents=True)

    fragment = 'lib/scripts/kopsrox-kernel.config'
    shutil.copyfile(dev.parent / fragment, checkout / fragment)
    script = wrapper.read_text()
    assert 'WORK=/tmp/kopsrox-kernel\n' in script
    assert 'INSTALL_DIR=/usr/share/pve-microvm\n' in script
    script = script.replace('WORK=/tmp/kopsrox-kernel\n', f'WORK="{work}"\n')
    script = script.replace('INSTALL_DIR=/usr/share/pve-microvm\n', f'INSTALL_DIR="{install_dir}"\n')
    test_wrapper = checkout / 'dev' / wrapper.name
    test_wrapper.write_text(script)

    for name in ('version', 'pve-microvm-6.12.config', 'pve-microvm-overlay.config',
                 'check-landlock.sh', 'check-erofs.sh', 'check-network.sh', 'check-apparmor.sh'):
        (fixture / 'kernel' / name).touch()
    (fixture / 'tools/lib/project-tmp.sh').touch()
    (fixture / 'tools/pve-microvm-env.sh').write_text('''\
pve_microvm_env() {
    export PVE_MICROVM_BUILD_DIR="${PROJECT_TMP_ROOT:-$PVE_MICROVM_TMP_ROOT}/build"
    mkdir -p "$PVE_MICROVM_BUILD_DIR"
}
''')
    write_shell(fixture / 'kernel/build-kernel.sh', '''\
source tools/pve-microvm-env.sh
pve_microvm_env kernel
[[ $# -eq 2 && $1 == --output ]]
output_parent=$(realpath -e "$(dirname "$2")")
if [[ "$output_parent" != "$(realpath "$PVE_MICROVM_BUILD_DIR")/"* ]]; then
    echo 'Kernel output must be strictly below the project build directory' >&2
    exit 1
fi
printf 'kernel fixture\\n' > "$2"
printf 'initrd fixture\\n' > "$output_parent/initrd-microvm"
echo 'Kernel and initrd ready'
''')
    write_shell(bin_dir / 'dpkg-query', 'exit 0\n')
    write_shell(bin_dir / 'curl', 'cp "$UPSTREAM_FIXTURE/$4" "$4"\n')
    write_shell(bin_dir / 'sudo', '''\
[[ "${!#}" == "$TEST_INSTALL_DIR/"* ]]
exec "$@"
''')

    env = {'PATH': f'{bin_dir}:{os.defpath}', 'UPSTREAM_FIXTURE': str(fixture),
           'TEST_INSTALL_DIR': str(install_dir)}
    if custom_root:
        env['PROJECT_TMP_ROOT'] = str(root / 'custom scratch/pve-microvm')
    result = subprocess.run(['bash', str(test_wrapper)], env=env, cwd=checkout,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (install_dir / 'vmlinuz-kopsrox').read_text() == 'kernel fixture\n'
    assert (install_dir / 'initrd-kopsrox').read_text() == 'initrd fixture\n'


if __name__ == '__main__':
    with TemporaryDirectory(prefix='kopsrox-kernel-test-', dir='/tmp') as temp:
        check_kernel_build(Path(temp) / 'default', custom_root=False)
        check_kernel_build(Path(temp) / 'override', custom_root=True)
    print('kernel build output checks passed')

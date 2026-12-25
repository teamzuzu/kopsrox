#!/usr/bin/env python3

import os
import re
import sys
from datetime import datetime
from shlex import quote

import requests

import kopsrox_config
from kopsrox_artifacts import k3s_config, k3s_registries, kopsrox_manifest
from kopsrox_config import (
    IMAGE_CONFIG_OPTS,
    cluster_id,
    cluster_name,
    config_hash,
    debian_version_at_least,
    disc_vms,
    extra_packages,
    image_info,
    k3s_version,
    local_exec,
    localpass,
    localsshkey,
    localuser,
    microvm_initrd,
    microvm_kernel,
    network_bridge,
    network_dns,
    nfs_server,
    oci_image,
    proxmox_storage,
    pve_run,
    vm_cpu,
    vm_ram,
    vmnames,
)
from kopsrox_kmsg import kabort, kmsg, kplan, kplan_tick, kstep
from kopsrox_proxmox import prox_destroy, qa_exec, qa_write


# patched copy of pve-microvm-template - the chroot needs the configured dns,
# and upstream's first boot installer blocks the guest agent on a missing network
def patch_microvm_template() -> str:
    kname = 'image_'

    # folded into the one chroot install, so no post-boot network dependency
    packages = [p for p in extra_packages.replace(',', ' ').split() if p]
    for pkg in ('vim-tiny', 'unzip'):
        if pkg not in packages:
            packages.append(pkg)
    if nfs_server != '' and 'nfs-common' not in packages:
        packages.append('nfs-common')
    with open('/usr/bin/pve-microvm-template') as source:
        template_script = source.read()
    base_pkgs = 'systemd systemd-sysv ca-certificates curl dbus'
    array_packages = f'PKGS=(iproute2 isc-dhcp-client {base_pkgs} udev)'
    if array_packages in template_script:
        package_patch = (
            array_packages,
            f'PKGS=(iproute2 {base_pkgs} udev sudo systemd-timesyncd '
            + ' '.join(map(quote, packages)) + ')',
        )
    else:
        udev = ' udev' if f'PKGS="iproute2 isc-dhcp-client {base_pkgs} udev"' in template_script else ''
        package_patch = (
            f'PKGS="iproute2 isc-dhcp-client {base_pkgs}{udev}"',
            f'PKGS="iproute2 {base_pkgs}{udev} sudo systemd-timesyncd {" ".join(packages)}"',
        )

    resolver = 'ensure_rootfs_resolver "$ROOTFS_DIR"'
    resolver_check = ''
    if 'pve_microvm_ensure_resolv_conf "$1"' in template_script:
        # Let upstream validate the rootfs destination before overriding its DNS.
        resolver_check = resolver + '\n'

    # ( old, new ) - each must match or upstream changed and we bail
    patches = [
        # upstream uses the host's dns, which the guest may not reach. rm -f
        # first - what it left may be a symlink
        (resolver,
         resolver_check + 'rm -f "$ROOTFS_DIR/etc/resolv.conf"\n'
         f'printf "nameserver %s\\n" {quote(network_dns)} > "$ROOTFS_DIR/etc/resolv.conf"'),
        ('''        ln -sf ../microvm-setup.service \\
            "$ROOTFS_DIR/etc/systemd/system/multi-user.target.wants/microvm-setup.service"''',
         '        : # kopsrox: microvm-setup not enabled'),

        package_patch,
        # with udev installed it would fight microvm-console for ttyS0
        ('systemctl enable serial-getty@ttyS0.service 2>/dev/null || true',
         'systemctl mask serial-getty@ttyS0.service 2>/dev/null || true'),
        ('log "Converting to template..."\nqm template "$TEMPLATE_VMID"',
         'log "Converting to template..."\n: # kopsrox: template conversion deferred to image_create()'),
    ]

    for old, new in patches:
        if old not in template_script:
            kabort(f'{kname}patch', f'pve-microvm-template patch failed - upstream changed?\n{old}')
        template_script = template_script.replace(old, new)

    # Newer Proxmox plugins classify VM disks as vm-vol.
    template_script = template_script.replace(
        "unless $type eq 'images' && defined($owner) && $owner == $vmid;",
        "unless ($type eq 'images' || $type eq 'vm-vol') && defined($owner) && $owner == $vmid;")

    # Preserve the unit's quotes and systemd dollar escapes through bash -c "...".
    if "<<'DEBIANSETUP'" not in template_script:
        template_script = re.sub(
            r'''^ExecStart=/bin/sh -c '\. /etc/microvm-static-net .*printf "\[Match\].*$''',
            lambda match: match[0].replace('"', r'\"').replace('$', r'\$'),
            template_script, flags=re.MULTILINE)

    patched_path = './lib/scripts/microvm-template.sh'
    open(patched_path, 'w').write(template_script)
    os.chmod(patched_path, 0o755)
    return patched_path


def image_create() -> None:
    kname = 'image_'
    microvm_version = kopsrox_config.microvm_ver
    requires_free_id = debian_version_at_least(microvm_version, '0.4.4~')

    current_config = kopsrox_config.template_conf.split('\n[', 1)[0]
    if cluster_id in disc_vms and not re.search(r'^template:[ \t]*1[ \t]*$', current_config, re.MULTILINE):
        kabort(f'{kname}check',
               f'VM {cluster_id} occupies the image template ID. '
               'It may be left over from a failed image build.\n'
               f'Inspect it with sudo qm config {cluster_id} and sudo qm status {cluster_id}.\n'
               f'If you confirm it is safe to remove, shut it down if running with '
               f'sudo qm shutdown {cluster_id}, then run sudo qm destroy {cluster_id}.\n'
               'Retry ./kopsrox.py image create after removing the VM.')

    replace_template = requires_free_id and cluster_id in disc_vms
    if replace_template:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            kabort(f'{kname}check',
                   f'Template {cluster_id} already exists. Run image create in a terminal to confirm replacement.')
        name_match = re.search(r'^name:[ \t]*([^\n]+)$', current_config, re.MULTILINE)
        template = f'{name_match[1]} (VM {cluster_id})' if name_match else f'VM {cluster_id}'
        try:
            answer = input(f'Permanently remove template {template} and build a replacement? [y/N] ')
        except (EOFError, KeyboardInterrupt):
            print()
            answer = ''
        if answer.strip().lower() not in ('y', 'yes'):
            kmsg(f'{kname}create', 'Image creation cancelled.')
            return

    kplan(7, f'creating {cluster_name}-i0 / {oci_image}')

    if not os.path.isfile('/usr/share/pve-microvm/vmlinuz'):
        kabort(f'{kname}check', 'pve-microvm not installed - see https://github.com/rcarmo/pve-microvm')

    missing = kopsrox_config.missing_kernel_files()
    if missing:
        kabort(f'{kname}check', missing)

    get_k3s_path = './lib/scripts/k3s.sh'
    if not os.path.isfile(get_k3s_path):
        kmsg(f'{kname}get-k3s', f'downloading script from https://get.k3s.io...')
        try:
            dl_k3s = requests.get('https://get.k3s.io')
            open(get_k3s_path, 'wb').write(dl_k3s.content)
        except Exception:
            kabort(f'{kname}check', f'unable to download get k3s script')
  
    open(f'./lib/manifests/kopsrox-{cluster_name}.yaml', 'w').write(kopsrox_manifest())
    open('./lib/manifests/config.yaml', 'w').write(k3s_config('master'))
    open('./lib/manifests/registries.yaml', 'w').write(k3s_registries())


    microvm_template = patch_microvm_template()
    # v0.4.3 checks storage before removing an existing template.
    if replace_template:
        live_config = pve_run(['cat', f'/etc/pve/qemu-server/{cluster_id}.conf'], kname = f'{kname}check')
        if live_config.stdout.strip() != kopsrox_config.template_conf.strip():
            kabort(f'{kname}check', f'Template VM {cluster_id} changed during setup. Inspect it and retry.')
        with kstep(f'{kname}remove', f'removing template {template}'):
            pve_run(['qm', 'destroy', str(cluster_id)], kname = f'{kname}remove')
    elif not debian_version_at_least(microvm_version, '0.4.3~') and cluster_id in disc_vms:
        prox_destroy(cluster_id)
    refresh_arg = '' if requires_free_id else ' --refresh'
    trust_arg = ' --trust-image' if debian_version_at_least(microvm_version, '0.4.6~') else ''

    with kstep(f'{kname}template', f'creating {cluster_name} template') as step:
        # pve-microvm >= 0.3.27 resolves its scratch root to /tmp, which is tmpfs
        # on a stock pve node - the extracted rootfs plus the raw/qcow2 disk would
        # be built in ram alongside the running cluster
        local_exec(f'sudo env PVE_MICROVM_TMP_ROOT=/var/cache/pve-microvm \
bash {microvm_template} --image {quote(oci_image)} --vmid {cluster_id} \
--name {cluster_name}-i0 --storage {proxmox_storage} --disk-size 4G --memory {vm_ram * 1024} \
--cores {vm_cpu} --bridge {network_bridge} --profile standard --no-docker{refresh_arg}{trust_arg} \
> kopsrox-image.log 2>&1 || {{ tail -n 30 kopsrox-image.log >&2; exit 1; }}')
    kplan_tick()

    # upstream kernels enable apparmor by default, and containerd then needs an
    # apparmor_parser the image does not ship - every pod would fail to start
    pve_run(['qm', 'set', str(cluster_id), '--cpu', 'host',
             '--args', f'-kernel {microvm_kernel} -initrd {microvm_initrd} '
             '-append "rdinit=/init console=ttyS0 root=/dev/vda rw ipv6.disable=1 net.ifnames=0 apparmor=0"'])
    kplan_tick()

    with kstep(f'{kname}k3s', f'installing {k3s_version}') as step:
        pve_run(['qm', 'start', str(cluster_id)])
        qa_write(cluster_id, '/root/k3s-install.sh', open(get_k3s_path).read(), '755')

        install_env = f'INSTALL_K3S_VERSION={k3s_version} INSTALL_K3S_SKIP_START=true INSTALL_K3S_SKIP_ENABLE=true'

        qa_write(cluster_id, '/etc/resolv.conf', f'nameserver {network_dns}\n')
        installed = qa_exec(cluster_id,
                            f'({install_env} /root/k3s-install.sh server > /k3s_install_server.log 2>&1 '
                            '|| { tail -n 20 /k3s_install_server.log; exit 1; }) && '
                            f'({install_env} /root/k3s-install.sh agent > /k3s_install_agent.log 2>&1 '
                            '|| { tail -n 20 /k3s_install_agent.log; exit 1; }) && '
                            'test -x /usr/local/bin/k3s && test -x /usr/local/bin/kubectl && '
                            'test -f /etc/systemd/system/k3s.service && '
                            'test -f /etc/systemd/system/k3s-agent.service && '
                            'rm -f /root/k3s-install.sh && echo installed')
        if installed != 'installed':
            kabort(f'{kname}k3s', 'k3s install failed or required files are missing. '
                   f'Check /k3s_install_server.log and /k3s_install_agent.log on VM {cluster_id}.\n'
                   + (installed if not installed.startswith('no output-') else ''))

        qa_exec(cluster_id,
                f'useradd -m -s /bin/bash -G sudo {localuser} 2>/dev/null; '
                f'echo {localuser}:{localpass} | chpasswd; '
                f'mkdir -p /home/{localuser}/.ssh /etc/sudoers.d /etc/rancher/k3s /var/lib/rancher/k3s/server/manifests')
        qa_write(cluster_id, f'/home/{localuser}/.ssh/authorized_keys', f'{localsshkey}\n', '600')
        qa_write(cluster_id, f'/etc/sudoers.d/{localuser}', f'{localuser} ALL=(ALL) NOPASSWD:ALL\n', '440')
        qa_write(cluster_id, f'/var/lib/rancher/k3s/server/manifests/kopsrox-{cluster_name}.yaml', kopsrox_manifest())
        qa_write(cluster_id, '/etc/rancher/k3s/registries.yaml', k3s_registries())
        qa_exec(cluster_id, f'chown -R {localuser}:{localuser} /home/{localuser}/.ssh')

        pve_run(['qm', 'shutdown', str(cluster_id)])
        local_exec(f'sudo qm template {cluster_id}')
    kplan_tick()

    img_ts = str(datetime.now())
    image_desc = f'''
cluster_name: {cluster_name}
oci_image: {oci_image}
k3s_version: {k3s_version}
created: {img_ts}
config_hash: {config_hash(IMAGE_CONFIG_OPTS)}'''

    pve_run(['qm', 'set', str(cluster_id), '--description', image_desc, '--tags', f'{cluster_name}'])
    kplan_tick()

def image_destroy() -> None:
    kname = 'image_'
    if cluster_id not in disc_vms:
        kmsg(f'{kname}destroy', f'{vmnames[cluster_id]} does not exist - nothing to do')
        return
    prox_destroy(cluster_id)


def run(cmd: str, arg: str | None = None) -> None:

    if cmd == 'create':
        image_create()

    if cmd == 'info':
        image_info()

    if cmd == 'destroy':
        image_destroy()

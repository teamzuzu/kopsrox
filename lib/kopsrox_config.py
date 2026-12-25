#!/usr/bin/env python3

import base64
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from configparser import ConfigParser
from datetime import datetime
from urllib.parse import unquote

import requests

from kopsrox_kmsg import kmsg, kabort, kstep, kplan, kplan_tick
from kopsrox_schema import validate


# local proxmox cli via sudo. qa_exec passes check=False - qm guest exec exits 0
# even when the guest command fails
def pve_run(args: list[str], input: str | None = None, timeout: int | None = None,
            check: bool = True, kname: str = 'proxmox_cli') -> subprocess.CompletedProcess:
    try:
        cp = subprocess.run(['sudo'] + args, text = True, capture_output = True, input = input, timeout = timeout)
    except Exception as e:
        kabort(kname, f'failed to run: {" ".join(args)}\n{e}')
    if check and cp.returncode != 0:
        kabort(kname, f'command failed: {" ".join(args)}\n{(cp.stderr or cp.stdout).strip()}')
    return cp


# every pve call goes through sudo, and a password prompt would land on captured
# stderr - kopsrox would look hung rather than failed. -n plus a closed stdin so
# it can never block, whatever the sudoers config
def sudo_check(kname: str) -> None:
    if os.geteuid() == 0:
        return
    try:
        cp = subprocess.run(['sudo', '-n', 'true'], stdin = subprocess.DEVNULL,
                            capture_output = True, timeout = 5)
    except Exception as e:
        kabort(kname, f'unable to run sudo: {e}')
    if cp.returncode != 0:
        kabort(kname, 'kopsrox needs to run qm / pvesm / pvesh as root, but sudo here wants a '
               f'password. either run kopsrox as root, or give {os.environ.get("USER", "this user")} '
               'a passwordless entry:\n'
               f'  echo "{os.environ.get("USER", "<user>")} ALL=(ALL) NOPASSWD:ALL" | '
               f'sudo tee /etc/sudoers.d/kopsrox')


MICROVM_RAW_URL = 'https://raw.githubusercontent.com/rcarmo/pve-microvm/main'

# the exact inputs dev/build-kopsrox-kernel.sh merges, in the order it merges them -
# both sides hash the same byte stream, so they must stay in step
KERNEL_BUILD_INPUTS = ('version', 'build-kernel.sh', 'pve-microvm-6.12.config', 'pve-microvm-overlay.config')
KOPSROX_KERNEL_CONFIG = './lib/scripts/kopsrox-kernel.config'

# ini options that only take effect via a rebuild. a hash of each group is recorded
# in the i0 / m1 descriptions and compared in init() - secrets are stored hashed
IMAGE_CONFIG_OPTS = ('oci_image', 'localuser', 'localpass', 'localsshkey', 'network_dns', 'extra_packages', 'nfs_server', 'nfs_path')
CLUSTER_CONFIG_OPTS = ('s3_endpoint', 'region', 'access_key', 'access_secret', 'bucket', 'masters', 'workers', 'kubelet_args')

def config_hash(names) -> str:
    g = globals()
    blob = '\n'.join(f'{n}={g.get(n, "")}' for n in names)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


# skip the pre-command drift reminder when replacing or removing the template,
# applying cluster settings, or reporting the full check
NO_DRIFT_NOTICE_CMDS = {('image', 'create'), ('image', 'destroy'), ('cluster', 'create'),
                       ('cluster', 'update'), ('cluster', 'restore'), ('config', 'check')}

# create builds the image, destroy is idempotent and config check validates an
# ini before the first build - the rest cannot do anything useful without one
NO_IMAGE_CMDS = {('image', 'create'), ('image', 'destroy'), ('config', 'check')}


# each drifted group as a ready-to-print line, [] when clean. an absent baseline
# is silent, so images / clusters built before the hashes existed never warn
def config_drift() -> list[str]:
    g = globals()
    drift = []

    image_k3s = re.search(r'k3s_version: (\S+)', g.get('cloud_image_desc', ''))
    if image_k3s and image_k3s.group(1) != g['k3s_version']:
        drift.append(f'kopsrox.ini k3s_version ({g["k3s_version"]}) differs from the image '
                     f'({image_k3s.group(1)}) - run "image create" to rebuild, then "k3s upgrade" '
                     f'to apply it to the running cluster')

    if g.get('image_config_hash_baked') and g['image_config_hash_baked'] != config_hash(IMAGE_CONFIG_OPTS):
        drift.append('kopsrox.ini image settings have changed since the image was built - run "image create"')

    if g.get('cluster_config_hash_baked') and g['cluster_config_hash_baked'] != config_hash(CLUSTER_CONFIG_OPTS):
        drift.append('kopsrox.ini cluster settings changed '
                     'since the cluster was built - run "cluster update" to apply')

    return drift


def microvm_version() -> str:
    return subprocess.run(['bash', '-c', "dpkg-query -W -f '${Version}' pve-microvm 2>/dev/null || echo none"],
                          text = True, capture_output = True).stdout.strip()


def debian_version_at_least(version: str, minimum: str) -> bool:
    return subprocess.run(['dpkg', '--compare-versions', version, 'ge', minimum],
                          capture_output=True).returncode == 0


# network calls, so only "config check" pays for them
def microvm_release_notice(kname: str) -> None:
    installed = microvm_version()
    try:
        release = requests.get('https://api.github.com/repos/rcarmo/pve-microvm/releases/latest', timeout=3).json()
        tag = release['tag_name']
        latest = next((match[1] for asset in release.get('assets', [])
                       if (match := re.fullmatch(r'pve-microvm_([^_]+)_all\.deb', asset['name']))), None)
    except Exception:
        return
    if installed == 'none':
        kmsg(kname, f'pve-microvm is not installed ( latest: {latest or tag} )', 'sys')
        return

    newer = subprocess.run(['dpkg', '--compare-versions', latest or tag.removeprefix('v'), 'gt', installed],
                           capture_output=True).returncode == 0
    available = f'latest: {latest}' if latest else f'latest release: {tag}'
    kmsg(kname, f'pve-microvm {installed} installed ( {available} )', 'sys' if newer else 'info')


def missing_kernel_files() -> str:
    missing = [f'{option} ({path})' for option, path in
               (('microvm_kernel', microvm_kernel), ('microvm_initrd', microvm_initrd))
               if not os.path.isfile(path)]
    if not missing:
        return ''
    return (f'missing guest boot files: {", ".join(missing)}. '
            'Run ./dev/build-kopsrox-kernel.sh from the repository on this Proxmox host, '
            'or point kopsrox.ini at an existing kopsrox kernel and initrd.')


# the guest kernel is unrelated to the proxmox host kernel. upstream also
# reconfigures it without bumping kernel/version ( landlock at 0.3.27, erofs at
# 0.3.28 ), so compare a hash of the build inputs as well
def kernel_notice(kname: str) -> None:
    missing = missing_kernel_files()
    if missing:
        kmsg(kname, missing, 'sys')
        return

    kernel_built = kernel_version(microvm_kernel)
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', kernel_built):
        kmsg(kname, f'cannot read the guest kernel version from {microvm_kernel}. '
             'Check microvm_kernel in kopsrox.ini or run ./dev/build-kopsrox-kernel.sh.', 'sys')
        return

    try:
        kernel_inputs = [requests.get(f'{MICROVM_RAW_URL}/kernel/{f}', timeout=3).content
                         for f in KERNEL_BUILD_INPUTS]
        kernel_inputs.append(open(KOPSROX_KERNEL_CONFIG, 'rb').read())
        kernel_latest = kernel_inputs[0].decode().strip()
        if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', kernel_latest):
            return
        kernel_id = hashlib.sha256(b''.join(kernel_inputs)).hexdigest()[:16]
        try:
            kernel_built_id = open(f'{microvm_kernel}.id').read().strip()
        except Exception:
            kernel_built_id = kernel_id
    except Exception:
        return

    if tuple(map(int, kernel_latest.split('.'))) > tuple(map(int, kernel_built.split('.'))):
        kmsg(kname, f'pve-microvm kernel {kernel_latest} is available ( kopsrox kernel: '
             f'{kernel_built} ) - run dev/build-kopsrox-kernel.sh, then "image create"', 'sys')
    elif kernel_built_id != kernel_id:
        kmsg(kname, f'pve-microvm kernel {kernel_latest} config has changed since the kopsrox '
             f'kernel was built - run dev/build-kopsrox-kernel.sh, then "image create"', 'sys')
    else:
        kmsg(kname, f'kopsrox kernel {kernel_built} ( current with pve-microvm )', 'info')


# version out of a bzImage header - the hand-built kernel has no dpkg entry
def kernel_version(path: str) -> str:
    try:
        with open(path, 'rb') as kernel_file:
            head = kernel_file.read(0x10000)
        if head[0x202:0x206] != b'HdrS':
            return ''
        off = int.from_bytes(head[0x20e:0x210], 'little') + 0x200
        return head[off:head.index(b'\x00', off)].decode().split()[0]
    except Exception:
        return ''


def kopsrox_img() -> str | bool:

    if globals().get('cloud_image_disk'):
        return cloud_image_disk

    for line in pve_run(['pvesm', 'list', proxmox_storage]).stdout.splitlines():
        parts = line.split()
        if parts and re.search(f'{cluster_id}-disk-0', parts[0]):
            return parts[0]

    return False

def list_kopsrox_vm() -> dict[int, str]:

    vmids = {}
    for line in pve_run(['bash', '-c', 'ls /etc/pve/qemu-server/*.conf 2>/dev/null']).stdout.splitlines():
        base = line.rsplit('/', 1)[-1]
        if not (base.endswith('.conf') and base[:-5].isdigit()):
            continue
        vmid = int(base[:-5])

        if (vmid >= cluster_id) and (vmid < (cluster_id + 10)):
            vmids[vmid] = proxmox_node

    return dict(sorted(vmids.items()))

def get_k3s_token() -> str | None:
    token_fname = f'{cluster_name}.k3stoken'
    if os.path.isfile(token_fname):
        raw = open(token_fname, "r").read()
        # a stray newline makes export_k3s_token report 'passwords different'
        if '\r' in raw or '\n' in raw:
            kabort(f'{cluster_name}_token', f'{token_fname} contains a line break or carriage return - '
                   f'a k3s token must be a single line with no trailing newline '
                   f"( fix: printf '%s' \"$(cat {token_fname})\" > {token_fname} )")
        return raw

def vmip(vmid: int) -> str:
    ip = f'{network_base}{(network_ip_prefix + (vmid - cluster_id))}'
    return ip

def local_exec(cmd: str) -> subprocess.CompletedProcess:
    cmd_run = subprocess.run(['bash', "-c", cmd], text=True, capture_output=True)

    if (cmd_run.returncode == 1 or cmd_run.stderr != ''):
        kabort('local_exec-process-error', f'{cmd}\n{cmd_run.stderr.strip()}')
    return cmd_run

def image_info() -> None:
    kname = f'image_'
    kmsg(f'{kname}desc', cloud_image_desc)
    kmsg(f'{kname}storage', kopsrox_img() or 'no template disk found')


def init(verb: str, cmd: str) -> None:
    g = globals()

    kopsrox_config = ConfigParser()
    kopsrox_config.read('kopsrox.ini')
    g.update(validate(kopsrox_config))

    g['kname'] = f'{g["cluster_name"]}_config-check'

    g['masterid'] = int(g['cluster_id']) + 1

    network_octs = g['network_ip'].split('.')
    g['network_base'] = f'{network_octs[0]}.{network_octs[1]}.{network_octs[2]}.'
    g['network_ip_prefix'] = int(network_octs[-1])

    g['region_string'] = ''
    if g['region']:
        g['region_string'] = g['region']

    g['suffixes'] = ['-i0', '-m1', '-m2', '-m3', '-u1', '-w1', '-w2', '-w3', '-w4', '-w5']
    g['vmnames'] = {
        g['cluster_id'] + i: f"{g['cluster_name']}{suffix}"
        for i, suffix in enumerate(g['suffixes'])
    }

    g['proxmox_node'] = socket.gethostname().split('.')[0]
    proxmox_node = g['proxmox_node']

    if not os.path.isdir(f'/etc/pve/nodes/{proxmox_node}'):
        kabort(g['kname'], f'this host ({proxmox_node}) does not look like a proxmox node - '
               'kopsrox must run on the pve node itself ( qm / pvesm / pvesh )')

    sudo_check(g['kname'])

    cluster_id = g['cluster_id']

    # all discovery in ONE ~0.02s sudo spawn; a pvesh / qm equivalent is ~1.4s each
    disc = pve_run(['bash', '-c',
        'echo "##STORAGE"; cat /etc/pve/storage.cfg 2>/dev/null; '
        'echo "##VMS"; '
        'for f in /etc/pve/qemu-server/*.conf; do [ -e "$f" ] || continue; '
        'v=$(basename "$f" .conf); p=/var/run/qemu-server/$v.pid; '
        'if [ -f "$p" ] && kill -0 "$(cat "$p" 2>/dev/null)" 2>/dev/null; then s=running; else s=stopped; fi; '
        'echo "$v $s"; done; '
        f'echo "##TEMPLATECONF"; cat /etc/pve/qemu-server/{cluster_id}.conf 2>/dev/null; '
        f'echo "##MASTERCONF"; cat /etc/pve/qemu-server/{cluster_id + 1}.conf 2>/dev/null; '
        # both confs are legitimately absent, so exit 0 or a failed cat kaborts
        'exit 0'],
        kname = g['kname']).stdout

    storage_block = disc.split('##STORAGE', 1)[-1].split('##VMS', 1)[0]
    vms_block = disc.split('##VMS', 1)[-1].split('##TEMPLATECONF', 1)[0]
    g['template_conf'], _, master_conf = disc.split('##TEMPLATECONF', 1)[-1].partition('##MASTERCONF')

    storage_names = re.findall(r'^\w+:\s+(\S+)', storage_block, re.MULTILINE)
    if g['proxmox_storage'] not in storage_names:
        kabort(g['kname'], f'{g["proxmox_storage"]} storage not found in /etc/pve/storage.cfg on {proxmox_node}')

    vm_storage = g['proxmox_vm_storage']
    # Check before restore removes any existing nodes. Normal clones validate their target in qm.
    if vm_storage and (verb, cmd) in {('config', 'check'), ('cluster', 'restore')}:
        result = pve_run(['pvesh', 'get', f'/nodes/{proxmox_node}/storage', '--storage', vm_storage,
                          '--content', 'images', '--enabled', '1', '--output-format', 'json'],
                         check = False, kname = g['kname'])
        if result.returncode or not any(store.get('active') for store in json.loads(result.stdout)):
            kabort(g['kname'], f'proxmox_vm_storage {vm_storage} must be enabled, active on '
                   f'{proxmox_node}, and support VM disk images')

    disc_vms = {}
    for line in vms_block.splitlines():
        parts = line.split()
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        vmid = int(parts[0])
        if cluster_id <= vmid < cluster_id + 10:
            disc_vms[vmid] = {'vmid': vmid, 'name': g['vmnames'].get(vmid, str(vmid)), 'status': parts[1]}
    g['disc_vms'] = disc_vms

    g['vms'] = {vmid: proxmox_node for vmid in sorted(disc_vms)}
    vms = g['vms']

    if (verb, cmd) not in NO_IMAGE_CMDS and cluster_id not in vms:
        kabort(g['kname'], f'{g["cluster_name"]} image not found - please run "kopsrox image create"')

    cfg = g['template_conf']
    desc_lines = [unquote(line[1:]) for line in cfg.splitlines() if line.startswith('#')]
    g['cloud_image_desc'] = '\n'.join(desc_lines)
    g['cloud_image_disk'] = ''
    current_config = cfg.split('\n[', 1)[0]
    disk_match = re.search(r'^scsi0:[ \t]*(?:file=)?([^,\s]+)', current_config, re.MULTILINE)
    if disk_match:
        g['cloud_image_disk'] = disk_match.group(1)

    # drift baselines - empty for older builds, keeping the notices below silent
    master_desc = '\n'.join(unquote(line[1:]) for line in master_conf.splitlines() if line.startswith('#'))
    image_hash_match = re.search(r'config_hash: (\S+)', g['cloud_image_desc'])
    cluster_hash_match = re.search(r'config_hash: (\S+)', master_desc)
    g['image_config_hash_baked'] = image_hash_match.group(1) if image_hash_match else ''
    g['cluster_config_hash_baked'] = cluster_hash_match.group(1) if cluster_hash_match else ''

    # the detail lives in "config check" - a normal run only points at it
    if (verb, cmd) not in NO_DRIFT_NOTICE_CMDS and config_drift():
        kmsg(g['kname'], 'config drift detected - run "./kopsrox.py config check"', 'sys')

    if verb in ['cluster', 'k3s', 'etcd', 'node']:
        for vmid in vms:
            if vmid != cluster_id and disc_vms[vmid].get('status') == 'stopped':
                kmsg(g['kname'], f'powering on {disc_vms[vmid].get("name")}', 'sys')
                pve_run(['qm', 'start', str(vmid)], kname = g['kname'])

    # agent-alive as a proxy for k3s-alive. a ~1.4s spawn, so only where consumed
    g['conf_check_master_up'] = False
    masterid = g['masterid']
    if (verb == 'cluster' or (verb == 'image' and cmd == 'create')) and disc_vms.get(masterid, {}).get('status') == 'running':
        if pve_run(['qm', 'agent', str(masterid), 'ping'], check = False, kname = g['kname']).returncode == 0:
            g['conf_check_master_up'] = True

    # normalise "sdn/<zone>/<vnet>" to the bare vnet - needed by every verb
    g['sdn_zone'] = ''
    if re.search('sdn/', g['network_bridge']):
        sdn_params = g['network_bridge'].split('/')
        if len(sdn_params) != 3 or not sdn_params[1] or not sdn_params[2]:
            kabort(g['kname'], f'unable to parse sdn config: "{g["network_bridge"]}"')
        g['sdn_zone'], g['network_bridge'] = sdn_params[1], sdn_params[2]

    # build prerequisites only - latency image info / destroy should not pay
    if verb == 'image' and cmd == 'create':

        # 0.3.24 floor: .22 is the layout the patches anchor on, .23 fixed
        # linked-clone disk format ( the raw fallback corrupts qcow2 ), .24
        # drops the rival guest-agent unit
        g['microvm_ver'] = microvm_version()
        microvm_ver = g['microvm_ver']
        if microvm_ver == 'none':
            kabort(g['kname'], 'pve-microvm is not installed - see README.md')
        if not debian_version_at_least(microvm_ver, '0.3.24'):
            kabort(g['kname'], f'pve-microvm {microvm_ver} is too old - kopsrox needs 0.3.24 or later')

        network_bridge = g['network_bridge']
        if not g['conf_check_master_up']:
            if not g['sdn_zone']:
                bridges = json.loads(pve_run(['pvesh', 'get', f'/nodes/{proxmox_node}/network',
                                              '--type', 'bridge', '--output-format', 'json'], kname = g['kname']).stdout)
                discovered_bridges = [b.get('iface') for b in bridges]
            else:
                content = json.loads(pve_run(['pvesh', 'get', f'/nodes/{proxmox_node}/sdn/zones/{g["sdn_zone"]}/content',
                                              '--output-format', 'json'], kname = g['kname']).stdout)
                discovered_bridges = [b.get('vnet') for b in content]

            if network_bridge not in discovered_bridges:
                kabort(g['kname'], f'"{network_bridge}" not found. valid bridges: {discovered_bridges}')

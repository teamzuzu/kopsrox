#!/usr/bin/env python3

import json
import re
from configparser import ConfigParser

from kopsrox_schema import unknown_options
from kopsrox_config import (bucket, cluster_id, cluster_name, config_drift, disc_vms, kernel_notice,
                            masterid, microvm_release_notice, proxmox_node, proxmox_storage,
                            proxmox_vm_storage, pve_run, s3_endpoint, template_conf, vmnames)
from kopsrox_kmsg import kmsg
from kopsrox_proxmox import qa_exec


# init() already aborted on a bad ini / missing storage, so reaching here is the pass
def config_check() -> None:
    kname = 'config_'

    # init() validated every option kopsrox knows about; this is the other
    # direction - what is in the file that kopsrox does NOT know about
    parser = ConfigParser()
    parser.read('kopsrox.ini')
    unknown = unknown_options(parser)
    if unknown:
        kmsg(f'{kname}ini', f'kopsrox.ini has {len(unknown)} unrecognised entry/entries, ignored - '
             f'check for typos: {", ".join(unknown)}', 'sys')
    else:
        kmsg(f'{kname}ini', 'kopsrox.ini valid', 'info')
    image_storage_check(f'{kname}storage')
    if proxmox_vm_storage:
        kmsg(f'{kname}storage', f'VM storage {proxmox_vm_storage} active', 'info')

    current = template_conf.split('\n[', 1)[0]
    if re.search(r'^template:[ \t]*1[ \t]*$', current, re.MULTILINE):
        kmsg(f'{kname}image', f'{vmnames[cluster_id]} present', 'info')
    elif cluster_id in disc_vms:
        unused = re.findall(r'^unused\d+:\s*([^,\s]+)', current, re.MULTILINE)
        disks = f' Unused volumes: {", ".join(unused)}.' if unused else ''
        kmsg(f'{kname}image', f'VM {cluster_id} occupies the template ID and may be left over from a failed build.'
             f'{disks} Inspect it with sudo qm config {cluster_id}.', 'err')
    else:
        kmsg(f'{kname}image', f'{cluster_name} image not found - run "image create"', 'sys')

    drift = config_drift()
    for line in drift:
        kmsg(f'{kname}drift', line, 'sys')
    if not drift:
        kmsg(f'{kname}drift', 'kopsrox.ini matches the built image and cluster', 'info')

    s3_check(kname)
    microvm_release_notice(f'{kname}microvm')
    kernel_notice(f'{kname}kernel')


def image_storage_check(kname: str) -> None:
    result = pve_run(['pvesh', 'get', f'/nodes/{proxmox_node}/storage', '--storage', proxmox_storage,
                      '--content', 'images', '--enabled', '1', '--format', '1', '--output-format', 'json'],
                     check = False, kname = kname)
    storage = next(iter(json.loads(result.stdout)), {}) if result.returncode == 0 else {}
    formats = storage.get('formats', {}).get('supported')
    if formats is None:
        formats = storage.get('format', [{}])[0]
    if not storage.get('active'):
        kmsg(kname, f'Image storage {proxmox_storage} must be enabled, active on {proxmox_node}, '
             'and support VM disk images.', 'err')
    elif storage.get('type') == 'lvm' and 'qcow2' in formats:
        kmsg(kname, f'Template disk verification fails on {proxmox_storage}. '
             'Proxmox deactivates the qcow2 LVM volume after import, leaving pve-microvm '
             'without a device to verify. The error is "imported backing volume is missing or empty". '
             'Set proxmox_storage to a different datastore for the template.', 'err')
    else:
        kmsg(kname, f'Image storage {proxmox_storage} active', 'info')


# the schema proves s3 is filled in, not that it works. only the master can prove
# that - "etcd-snapshot ls" exercises endpoint, credentials and bucket together
def s3_check(kname: str) -> None:
    if disc_vms.get(masterid, {}).get('status') != 'running':
        kmsg(f'{kname}s3', f'{s3_endpoint}/{bucket} - not verified ( no running master )')
        return

    # qa_exec defaults to a 600s timeout - a blackholed endpoint would hang the check
    out = qa_exec(masterid, 'k3s etcd-snapshot ls 2>&1', timeout = 30, fatal = False)
    fatal = [line for line in out.splitlines() if re.search('level=fatal', line)]
    if not out.strip():
        kmsg(f'{kname}s3', f'{s3_endpoint}/{bucket} - check timed out or the agent did not answer', 'err')
        return
    if fatal:
        kmsg(f'{kname}s3', f'{s3_endpoint}/{bucket} unreachable - etcd snapshots and cluster '
             f'restore will fail\n{fatal[0]}', 'err')
        return
    kmsg(f'{kname}s3', f'{s3_endpoint}/{bucket} reachable')


def run(cmd: str, arg: str | None = None) -> None:

    if cmd == 'check':
        config_check()

#!/usr/bin/env python3

# checks for lib/kopsrox_schema.py - pure, no proxmox needed

import sys, io, contextlib
sys.path[0:0] = ['lib/']

from configparser import ConfigParser
from kopsrox_schema import SCHEMA, validate, render_ini

VALID_SSHKEY = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINkh+xKu9IA3Q+TE3+BAwiid8b1ThwSh1aDjYCUOSo1/ test@kopsrox'

# the shipped ini is deliberately not valid as-is: the ssh key and the s3 block
# are placeholders a user must replace, so every test starts from a real one
VALID_S3 = {'s3_endpoint': 's3.example.com', 's3_access-key': 'AKIAreal',
            's3_access-secret': 'realsecret', 's3_bucket': 'mybucket'}

def fresh_parser():
  rendered = io.StringIO()
  render_ini().write(rendered)
  parser = ConfigParser()
  parser.read_string(rendered.getvalue())
  parser.set('kopsrox', 'localsshkey', VALID_SSHKEY)
  for name, value in VALID_S3.items():
    parser.set('kopsrox', name, value)
  return parser

def expect_abort(mutate, expect = None):
  parser = fresh_parser()
  mutate(parser)
  out = io.StringIO()
  try:
    with contextlib.redirect_stdout(out):
      validate(parser)
  except SystemExit as e:
    assert e.code == 1, f'abort should exit 1 not {e.code}'
    if expect:
      assert expect in out.getvalue(), f'expected {expect!r} in abort, got: {out.getvalue().strip()}'
    return
  assert False, 'expected validate() to abort'

rendered_config = render_ini()
for entry in SCHEMA:
  if entry['commented']:
    assert not rendered_config.has_option('kopsrox', entry['name']), entry['name']
  else:
    assert rendered_config.has_option('kopsrox', entry['name']), f"{entry['name']} missing from rendered ini"

values = validate(fresh_parser())
assert values['cluster_name'] == 'mycluster', values['cluster_name']
assert values['cluster_id'] == 620 and type(values['cluster_id']) is int
assert values['masters'] == 1 and type(values['masters']) is int
assert values['region'] == '', 'commented s3_region should fall back to empty'
assert values['access_key'] == VALID_S3['s3_access-key'], 'hyphenated ini name must map to access_key'
assert values['microvm_kernel'] == '/usr/share/pve-microvm/vmlinuz-kopsrox'
assert values['microvm_initrd'] == '/usr/share/pve-microvm/initrd-kopsrox'
assert values['extra_packages'] == 'nfs-common'
assert values['proxmox_vm_storage'] == ''

parser = fresh_parser()
parser.set('kopsrox', 'proxmox_vm_storage', 'fast-zfs')
values = validate(parser)
assert values['proxmox_storage'] == 'local-lvm'
assert values['proxmox_vm_storage'] == 'fast-zfs'
parser.set('kopsrox', 'proxmox_vm_storage', '')
assert validate(parser)['proxmox_vm_storage'] == ''

for entry in SCHEMA:
  assert entry['var'].isidentifier(), entry['var']

expect_abort(lambda p: p.remove_option('kopsrox', 'cluster_name'))
expect_abort(lambda p: p.remove_option('kopsrox', 'k3s_version'))
expect_abort(lambda p: p.set('kopsrox', 'localuser', ''))
expect_abort(lambda p: p.set('kopsrox', 'vm_ram', 'x'))
expect_abort(lambda p: p.set('kopsrox', 'masters', '2'))
expect_abort(lambda p: p.set('kopsrox', 'cluster_id', '99'))
expect_abort(lambda p: p.set('kopsrox', 'localsshkey', 'notakey'))
expect_abort(lambda p: p.set('kopsrox', 'localsshkey', 'ssh-rsa cioieocieo'),
             expect = 'still the placeholder')   # rejected as a placeholder, not as malformed
expect_abort(lambda p: p.set('kopsrox', 'localsshkey', 'ssh-ed25519'))                    # no blob
expect_abort(lambda p: p.set('kopsrox', 'localsshkey', 'ssh-ed25519 not!base64!'))        # bad base64
expect_abort(lambda p: p.set('kopsrox', 'localsshkey', 'ssh-rsa ' + VALID_SSHKEY.split()[1]))  # ed25519 blob under ssh-rsa type - type/blob mismatch
expect_abort(lambda p: p.set('kopsrox', 'vm_cpu', '0'))
expect_abort(lambda p: p.set('kopsrox', 'vm_disk', '10'))
expect_abort(lambda p: p.set('kopsrox', 'vm_ram', '1'))

# s3 is required for kopsrox to operate ( etcd snapshot / cluster restore ), so
# the placeholders the ini ships with must not pass as a real config
S3_REQUIRED = ('s3_endpoint', 's3_access-key', 's3_access-secret', 's3_bucket')
for name in S3_REQUIRED:
  placeholder = next(e['default'] for e in SCHEMA if e['name'] == name)
  expect_abort(lambda p, n = name, v = placeholder: p.set('kopsrox', n, v),
               expect = 'etcd snapshots and cluster restore')   # still the shipped placeholder
  expect_abort(lambda p, n = name: p.set('kopsrox', n, ''))                   # blank
  expect_abort(lambda p, n = name: p.remove_option('kopsrox', n))             # missing

# a bucket that happens to match ANOTHER option's placeholder is still fine -
# must_change compares each option against its own default, not the union
ok = fresh_parser(); ok.set('kopsrox', 's3_bucket', 'kopsrox')
assert validate(ok)['bucket'] == 'kopsrox'

# region stays genuinely optional
assert validate(fresh_parser())['region'] == ''
pr = fresh_parser(); pr.set('kopsrox', 's3_region', 'us-east-1')
assert validate(pr)['region'] == 'us-east-1'

parser = fresh_parser()
parser.set('kopsrox', 'extra_packages', '')
assert validate(parser)['extra_packages'] == ''

# unknown_options() - a typo'd option name is otherwise silently ignored, and if
# it shadows a commented option the real one quietly falls back to its default
from kopsrox_schema import unknown_options

assert unknown_options(fresh_parser()) == [], 'a clean ini must report nothing'

up = fresh_parser(); up.set('kopsrox', 'not_an_option', '1')
assert unknown_options(up) == ['not_an_option'], unknown_options(up)

up = fresh_parser(); up.set('kopsrox', 's3_buckett', 'typo')
assert unknown_options(up) == ['s3_buckett'], unknown_options(up)

# a commented option the user has uncommented is expected, not unknown
up = fresh_parser(); up.set('kopsrox', 's3_region', 'us-east-1')
assert unknown_options(up) == [], unknown_options(up)

# every schema name must be recognised, hyphens and all
up = fresh_parser()
for entry in SCHEMA:
  up.set('kopsrox', entry['name'], 'x')
assert unknown_options(up) == [], unknown_options(up)

up = fresh_parser(); up.add_section('extra')
assert unknown_options(up) == ['[extra]'], unknown_options(up)

up = fresh_parser(); up.set('kopsrox', 'zzz', '1'); up.set('kopsrox', 'aaa', '1')
assert unknown_options(up) == ['aaa', 'zzz'], 'sorted for stable output'

# importing kopsrox_config is safe - the proxmox work is all inside init()
from kopsrox_config import kernel_version

# minimal bzImage header: 'HdrS' at 0x202, LE offset at 0x20e -> string at +0x200
def fake_bzimage(version, magic = b'HdrS', str_off = 0x1000):
  buf = bytearray(0x10000)
  buf[0x202:0x206] = magic
  buf[0x20e:0x210] = str_off.to_bytes(2, 'little')
  ver = version.encode() + b'\x00'
  buf[0x200 + str_off:0x200 + str_off + len(ver)] = ver
  return bytes(buf)

def write_tmp(blob):
  import tempfile
  fh = tempfile.NamedTemporaryFile(delete = False)
  fh.write(blob)
  fh.close()
  return fh.name

assert kernel_version(write_tmp(fake_bzimage('6.12.99'))) == '6.12.99'
assert kernel_version(write_tmp(fake_bzimage('6.12.22 (u@h) #1 SMP Wed Jul 29'))) == '6.12.22'

assert kernel_version(write_tmp(fake_bzimage('6.12.99', magic = b'XXXX'))) == '', 'bad magic'
assert kernel_version(write_tmp(b'not a kernel')) == '', 'too short'
assert kernel_version('/nonexistent/vmlinuz-kopsrox') == '', 'missing file'
assert kernel_version(write_tmp(fake_bzimage('6.12.99', str_off = 0xfffe))) == '', 'offset past the buffer'

import os
real = '/usr/share/pve-microvm/vmlinuz-kopsrox'
if os.path.isfile(real):
  assert kernel_version(real)[:1].isdigit(), f'unexpected version from {real}'

# config_drift() - pure given the globals init() sets, so no proxmox needed
import kopsrox_config
from kopsrox_config import config_drift, config_hash, IMAGE_CONFIG_OPTS, CLUSTER_CONFIG_OPTS
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, mock_open, patch

with patch.object(kopsrox_config.requests, 'get') as get, patch.object(kopsrox_config, 'kmsg') as log:
  release = {'tag_name': 'v0.4.3', 'assets': [{'name': 'pve-microvm_0.4.3-1_all.deb'}]}
  get.return_value.json.return_value = release
  with patch.object(kopsrox_config, 'microvm_version', return_value='0.4.3-1'):
    kopsrox_config.microvm_release_notice('config_microvm')
    log.assert_called_with('config_microvm', 'pve-microvm 0.4.3-1 installed ( latest: 0.4.3-1 )', 'info')
    release['assets'][0]['name'] = 'pve-microvm_0.4.3-2_all.deb'
    kopsrox_config.microvm_release_notice('config_microvm')
    log.assert_called_with('config_microvm', 'pve-microvm 0.4.3-1 installed ( latest: 0.4.3-2 )', 'sys')
    release['assets'].clear()
    kopsrox_config.microvm_release_notice('config_microvm')
    log.assert_called_with('config_microvm', 'pve-microvm 0.4.3-1 installed ( latest release: v0.4.3 )', 'info')

with TemporaryDirectory() as directory:
  kernel = Path(directory) / 'guest-kernel'
  initrd = Path(directory) / 'guest-initrd'
  with patch.multiple(kopsrox_config, create=True, microvm_kernel=str(kernel), microvm_initrd=str(initrd)):
    with patch.object(kopsrox_config.requests, 'get') as get, patch.object(kopsrox_config, 'kmsg') as log:
      kopsrox_config.kernel_notice('config_kernel')
      message = log.call_args.args[1]
      assert str(kernel) in message and str(initrd) in message
      assert './dev/build-kopsrox-kernel.sh' in message

      kernel.write_bytes(fake_bzimage('6.12.99'))
      kopsrox_config.kernel_notice('config_kernel')
      message = log.call_args.args[1]
      assert str(initrd) in message and str(kernel) not in message

      initrd.touch()
      kernel.write_bytes(b'not a kernel')
      kopsrox_config.kernel_notice('config_kernel')
      assert 'cannot read the guest kernel version' in log.call_args.args[1]
      get.assert_not_called()

      kernel.write_bytes(fake_bzimage('6.12.99'))
      get.return_value.content = b'not a version'
      log.reset_mock()
      kopsrox_config.kernel_notice('config_kernel')
      log.assert_not_called()

def drift_globals(**over):
  base = dict(k3s_version = 'v1.34.1+k3s1', cloud_image_desc = 'k3s_version: v1.34.1+k3s1',
              oci_image = 'ubuntu:24.04', localuser = 'u', localpass = 'p', localsshkey = 'k',
              network_dns = '1.1.1.1', extra_packages = '', nfs_server = '', nfs_path = '',
              s3_endpoint = '', region = '', access_key = '', access_secret = '', bucket = '',
              masters = 1, workers = 1, kubelet_args = '')
  vars(kopsrox_config).update(base)
  vars(kopsrox_config).update(image_config_hash_baked = config_hash(IMAGE_CONFIG_OPTS),
                              cluster_config_hash_baked = config_hash(CLUSTER_CONFIG_OPTS))
  vars(kopsrox_config).update(over)

drift_globals()
assert config_drift() == [], 'matching baselines must report no drift'

drift_globals(k3s_version = 'v1.36.3+k3s1')
assert len(config_drift()) == 1 and 'k3s_version' in config_drift()[0], config_drift()

drift_globals(extra_packages = 'htop')
assert len(config_drift()) == 1 and 'image settings' in config_drift()[0], config_drift()

drift_globals(workers = 3)
assert len(config_drift()) == 1 and 'cluster settings' in config_drift()[0], config_drift()

drift_globals(k3s_version = 'v1.36.3+k3s1', extra_packages = 'htop', workers = 3)
assert len(config_drift()) == 3, config_drift()

# no baseline recorded - images/clusters built before the hashes existed never warn
drift_globals(extra_packages = 'htop', workers = 3,
              image_config_hash_baked = '', cluster_config_hash_baked = '')
assert config_drift() == [], 'absent baselines must stay silent'

# no image yet ( config check on a fresh install ) - empty description, nothing to compare
drift_globals(cloud_image_desc = '', image_config_hash_baked = '', cluster_config_hash_baked = '')
assert config_drift() == [], 'no image must stay silent'

# sudo_check() - kopsrox drives proxmox through sudo, so a password prompt would
# hang on captured stderr. patched here so the negative path is testable
from kopsrox_config import sudo_check

class FakeRun:
  def __init__(self, returncode): self.returncode = returncode

def with_sudo(euid, returncode):
  real_geteuid, real_run = kopsrox_config.os.geteuid, kopsrox_config.subprocess.run
  calls = []
  kopsrox_config.os.geteuid = lambda: euid
  kopsrox_config.subprocess.run = lambda *a, **kw: (calls.append(a[0]), FakeRun(returncode))[1]
  try:
    with contextlib.redirect_stdout(io.StringIO()):
      sudo_check('test_sudo')
    return 'ok', calls
  except SystemExit as e:
    return e.code, calls
  finally:
    kopsrox_config.os.geteuid, kopsrox_config.subprocess.run = real_geteuid, real_run

result, calls = with_sudo(euid = 0, returncode = 1)
assert result == 'ok', 'root must pass regardless of sudo'
assert calls == [], 'root must not spawn sudo at all'

result, calls = with_sudo(euid = 1000, returncode = 0)
assert result == 'ok', 'passwordless sudo must pass'
assert calls == [['sudo', '-n', 'true']], calls

result, calls = with_sudo(euid = 1000, returncode = 1)
assert result == 1, f'sudo needing a password must abort with exit 1, got {result}'

parser = fresh_parser()
settings = validate(parser)
template_id = settings['cluster_id']
volume = f'qnap-iscsi:vm-{template_id}-disk-2.qcow2'
discovery = (f"##STORAGE\nlvm: {settings['proxmox_storage']}\n##VMS\n{template_id} stopped\n"
             f'##TEMPLATECONF\n#k3s_version: v0.0.1\nscsi0: {volume},size=4G\n'
             f'[old]\nscsi0: qnap-iscsi:vm-{template_id}-disk-0,size=4G\n##MASTERCONF\n')
with (patch.object(parser, 'read'),
      patch.object(kopsrox_config, 'ConfigParser', return_value=parser),
      patch.object(kopsrox_config.os.path, 'isdir', return_value=True),
      patch.object(kopsrox_config, 'sudo_check'),
      patch.object(kopsrox_config, 'pve_run') as pve,
      patch.object(kopsrox_config, 'kmsg') as log):
  pve.return_value.stdout = discovery
  kopsrox_config.init('image', 'destroy')
  assert config_drift(), 'expected the old template version to produce drift'
  log.assert_not_called()
  kopsrox_config.image_info()
  log.assert_called_with('image_storage', volume)

  import verb_image
  with (patch.object(verb_image, 'prox_destroy') as destroy,
        patch.object(kopsrox_config, 'cloud_image_disk', '')):
    log.reset_mock()
    verb_image.image_destroy()
    destroy.assert_called_once_with(template_id)
    log.assert_not_called()
  pve.assert_called_once()

template_conf = f'name: rancher-i0\ntemplate: 1\nscsi0: {volume},size=4G\n'
with (contextlib.redirect_stdout(io.StringIO()) as output,
      patch.object(output, 'isatty', return_value=True),
      patch.object(sys.stdin, 'isatty', return_value=True) as terminal,
      patch('builtins.input') as prompt,
      patch('builtins.open', mock_open()),
      patch.object(verb_image.os.path, 'isfile', return_value=True),
      patch.multiple(kopsrox_config, create=True, microvm_ver='0.4.7-1',
                     template_conf=template_conf, missing_kernel_files=lambda: ''),
      patch.multiple(verb_image, patch_microvm_template=Mock(return_value='/tmp/template.sh'),
                     pve_run=Mock(), local_exec=Mock(), qa_write=Mock(),
                     qa_exec=Mock(return_value='installed'), kplan=Mock(), kplan_tick=Mock(),
                     kstep=lambda *args: contextlib.nullcontext(), kopsrox_manifest=Mock(return_value=''),
                     k3s_config=Mock(return_value=''), k3s_registries=Mock(return_value=''))):
  prompt.return_value = ''
  verb_image.image_create()
  assert f'rancher-i0 (VM {template_id})' in prompt.call_args.args[0]
  verb_image.pve_run.assert_not_called()
  verb_image.local_exec.assert_not_called()

  prompt.reset_mock()
  terminal.return_value = False
  try:
    verb_image.image_create()
  except SystemExit as e:
    assert e.code == 1
  else:
    raise AssertionError('non-interactive replacement must fail')
  prompt.assert_not_called()
  verb_image.pve_run.assert_not_called()
  verb_image.local_exec.assert_not_called()

  terminal.return_value = True
  prompt.return_value = 'yes'
  verb_image.pve_run.return_value.stdout = template_conf.replace('name: rancher-i0', 'name: different')
  try:
    verb_image.image_create()
  except SystemExit as e:
    assert e.code == 1
  else:
    raise AssertionError('replacement must stop if the template config changed')
  assert 'changed during setup' in output.getvalue()
  verb_image.pve_run.assert_called_once_with(['cat', f'/etc/pve/qemu-server/{template_id}.conf'],
                                             kname='image_check')
  verb_image.local_exec.assert_not_called()

  verb_image.pve_run.reset_mock()
  verb_image.pve_run.return_value.stdout = template_conf
  verb_image.pve_run.side_effect = [verb_image.pve_run.return_value, SystemExit(1)]
  try:
    verb_image.image_create()
  except SystemExit as e:
    assert e.code == 1
  else:
    raise AssertionError('replacement must stop if Proxmox refuses deletion')
  verb_image.local_exec.assert_not_called()

  verb_image.pve_run.reset_mock()
  verb_image.pve_run.side_effect = None
  build = Mock()
  build.attach_mock(verb_image.pve_run, 'pve_run')
  build.attach_mock(verb_image.local_exec, 'local_exec')
  verb_image.image_create()
  assert build.mock_calls[1].args[0] == ['qm', 'destroy', str(template_id)]
  assert build.mock_calls[2][0] == 'local_exec' and '--refresh' not in build.mock_calls[2].args[0]

print('config schema tests OK')

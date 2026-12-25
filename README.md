# kopsrox

kopsrox is a script to create and manage [k3s](https://k3s.io) clusters on [Proxmox VE](https://www.proxmox.com/). 

the k3s vm nodes are lightweight microvms from the [pve-microvm](https://github.com/rcarmo/pve-microvm) project. 

- Microvms boot in about one second and are built from a plain OCI image (default `ubuntu:26.04`)
- Master and worker nodes are added or removed by editing a single config file and running one command.
- [kube-vip](https://kube-vip.io/) is built in, providing a highly available VIP for the Kubernetes API and Traefik.
- Storage is provided by the k3s local-path provisioner, with an optional NFS-backed storage class.
- Etcd snapshots can be pushed and restored from S3-compatible storage with a single command.
- All node configuration happens through the QEMU guest agent — no cloud-init/SSH required.
- Kubeconfig and k3s join token are exported automatically.
- Built in drift monitoring. 

latest release: https://github.com/teamzuzu/kopsrox/releases

## Requirements

- A Proxmox VE 9.0 or later host with root access, or a user that can `sudo` without a password — kopsrox runs directly on the Proxmox node, and checks this on startup.
- [pve-microvm](https://github.com/rcarmo/pve-microvm) v0.3.24 or later, installed on the node. The latest release reviewed for kopsrox compatibility is [v0.4.6](https://github.com/rcarmo/pve-microvm/releases/tag/v0.4.6). Run `./kopsrox.py config check` to check for newer releases.
- A network with internet access, configured in Proxmox as a bridge or a Proxmox SDN network.
- A range of 10 free VM IDs (for example, 600–610).
- A range of 10 free IPs on that network (for example, 192.168.0.160–192.168.0.170).
- An S3-compatible bucket (Cloudflare R2, Backblaze B2, MinIO, …)

## Installation

Create a kopsrox user and make sure they can sudo

```
echo "kopsrox ALL=(ALL) NOPASSWD:ALL" | sudo tee /etc/sudoers.d/kopsrox
```

Install the Python dependencies:

```
sudo apt install python3-requests -y
```

Install pve-microvm — see the [pve-microvm installation docs](https://github.com/rcarmo/pve-microvm/blob/main/docs/installation.md):

```
curl -sLO $(curl -s https://api.github.com/repos/rcarmo/pve-microvm/releases/latest | grep browser_download_url | grep '.deb' | cut -d'"' -f4)
sudo dpkg -i pve-microvm_*.deb
```

With pve-microvm v0.4.4 or later, `image create` asks before deleting an existing template and rebuilding it at the same ID. Press Enter to cancel or answer `y` to proceed. This confirmation requires a terminal. Proxmox can block removal while linked clones still depend on the template. Upstream validates that `proxmox_storage` is enabled, active on this node, and supports VM disks.

`image create` trusts the configured `oci_image` automatically. Use an OCI image from a source you trust because template preparation runs image code as root on the Proxmox host.

New templates built with v0.4.6 inherit the upstream guest agent's virtio-port discovery fix. For existing guests or templates, apply the [upstream guest-agent repair](https://github.com/rcarmo/pve-microvm/blob/v0.4.6/docs/known-issues.md#repair-guest-agent-discovery-in-an-existing-guest) or rebuild and use the new template for future clones. The host package upgrade alone requires no kopsrox kernel rebuild or guest restart.

If a failed build leaves a regular VM at the template ID, `image create` stops and prints the recovery commands. Check `kopsrox-image.log` and inspect the VM with `sudo qm config <vmid>` and `sudo qm status <vmid>`. Once you confirm it is safe to remove, shut it down if running with `sudo qm shutdown <vmid>`, then remove it with `sudo qm destroy <vmid>` and retry `image create`.

`config check` flags LVM image storage that offers qcow2. Proxmox deactivates the imported logical volume before pve-microvm verifies it, which can leave a regular VM with an unused disk and the error `imported backing volume is missing or empty`. Choose different template storage with `proxmox_storage`. The VM disk storage can be configured separately with `proxmox_vm_storage`.

Build the kopsrox microvm kernel. This is a one-time step — the stock pve-microvm kernel is missing features k3s requires, such as VXLAN and veth:

```
./dev/build-kopsrox-kernel.sh
```

This fetches [pve-microvm's kernel builder](https://github.com/rcarmo/pve-microvm/tree/main/kernel), merges in the k3s configuration fragment from `lib/scripts/kopsrox-kernel.config`, and installs `/usr/share/pve-microvm/vmlinuz-kopsrox` and `initrd-kopsrox`. The upstream builder checks for a statically linked BusyBox with the applets its initrd needs.

## Configuration

Run `./kopsrox.py` once and a default `kopsrox.ini` will be generated. Edit it for your setup. Most values are self-explanatory; the following are worth understanding before your first run:

| Option | Purpose |
| --- | --- |
| `proxmox_storage` | Proxmox storage for the image template. |
| `proxmox_vm_storage` | Optional Proxmox storage for new masters, workers, and utility VMs. Setting it creates full clones on that storage. Leave it blank to use linked clones on the template storage. |
| `localsshkey` | **required** make sure you have working ssh access |
| `network_bridge` | The Proxmox bridge nodes attach to. For a Proxmox SDN, give the zone and vnet as `sdn/<zone>/<vnet>`. The image template is built on this bridge too, so it must have internet access. |
| `network_mtu` | Applied inside each node. Set to 1450 when using a Proxmox SDN network. |
| `nfs_server` / `nfs_path` | Optional. Set both to add an `nfs` storage class backed by an external NFS server, alongside the default local-path. Baked into the image, so changing them needs an `image create`. |
| `s3_*` | **required** `s3_region` is optional; the rest must be real values — kopsrox refuses to run while they are still the placeholders the generated ini ships with. |

For example, install the image template on `local-lvm` and put new VM disks on a storage named `fast-zfs`.

```ini
proxmox_storage = local-lvm
proxmox_vm_storage = fast-zfs
```

`config check` verifies that the VM storage is enabled, active on the node, and supports VM disk images. The setting applies to newly cloned VMs, including during cluster restore. Existing VM disks stay where they are, and you can reuse the current template.

New templates and VMs explicitly set the Proxmox CPU type to `host`. Older microVMs with no CPU type set may display `kvm64` in Proxmox while using the pve-microvm default of `host` at runtime.

### VM ID and IP layout

kopsrox uses a static ID/IP scheme derived from `cluster_id` and `network_ip`. For example:

```
network_ip = 192.168.0.170
cluster_id = 620
cluster_name = kopsrox
```

produces this layout:

| # | VM ID | IP | Role | Hostname |
| --- | --- | --- | --- | --- |
| 0 | 620 | 192.168.0.170 | image / VIP | kopsrox-i0 |
| 1 | 621 | 192.168.0.171 | master 1 | kopsrox-m1 |
| 2 | 622 | 192.168.0.172 | master 2 | kopsrox-m2 |
| 3 | 623 | 192.168.0.173 | master 3 | kopsrox-m3 |
| 4 | 624 | 192.168.0.174 | utility | kopsrox-u1 |
| 5 | 625 | 192.168.0.175 | worker 1 | kopsrox-w1 |
| 6 | 626 | 192.168.0.176 | worker 2 | kopsrox-w2 |
| 7 | 627 | 192.168.0.177 | worker 3 | kopsrox-w3 |
| 8 | 628 | 192.168.0.178 | worker 4 | kopsrox-w4 |
| 9 | 629 | 192.168.0.179 | worker 5 | kopsrox-w5 |

`network_ip` itself (here, 192.168.0.170) is the kube-vip VIP — a highly available address for the Kubernetes API and Traefik when running 3 masters.

## Getting started

With `kopsrox.ini` configured, a cluster is three commands away.

**Build the image** Builds a microvm template from the configured OCI image with k3s already baked in (takes a few minutes — watch `kopsrox-image.log` if curious):

```
./kopsrox.py image create
```

**Create the cluster** 

Creates the -m1 master server, exports `<cluster_name>.kubeconfig` and `<cluster_name>.k3stoken` 

```
./kopsrox.py cluster create
```

**Use it**

```
./kopsrox.py cluster info
./kopsrox.py k3s kubectl get pods -A
kubectl --kubeconfig=<cluster_name>.kubeconfig get nodes
```

**Scale it** 

Edit `kopsrox.ini` — for example, set `workers = 3` or `masters = 3`— then:

```
./kopsrox.py cluster update
```

**Back it up** 

Make sure your S3 details are correct and backup your cluster just like this:

```
./kopsrox.py etcd snapshot

```

**Restore it.** 

Rebuilds the whole cluster from the latest S3 snapshot, even if every node is gone. Pass a snapshot name (from `etcd list`) to restore a specific one:

```
./kopsrox.py cluster restore
./kopsrox.py cluster restore kopsrox-mycluster-1700000000
```

## Command reference

`./kopsrox.py [verb] [command] [arg]`

### config

- **check** — runs the full config checks in one place: validates `kopsrox.ini`, flags any entry in it that kopsrox does not recognise (a misspelt option is otherwise silently ignored, and the real one quietly keeps its default), confirms `proxmox_storage` and the image template exist, reports any drift between the ini and what was actually built (k3s version, image settings, cluster settings), and checks upstream for a newer pve-microvm release or guest kernel. Every other command skips all of this and prints at most a one-line `config drift detected` hint, so they stay fast. Works before the first `image create`.

### image

- **create** — builds a cluster-specifc microvm template from the OCI image set in `kopsrox.ini`

### cluster

- **create** — creates a fresh cluster: clones the template into master (and worker) nodes per `kopsrox.ini`, . Safe to re-run — if a working master already exists, it behaves like `cluster update`.
  
- **update** — reconciles the running cluster against `masters` / `workers` in `kopsrox.ini`, adding or draining and removing nodes as needed.
  
- **info** — lists VM IDs, hostnames, IPs, and which Proxmox host each node runs on, plus `kubectl get nodes`. Shows which node currently holds the VIP.
  
- **restore [snapshot]** — rebuilds the whole cluster from an S3 etcd snapshot, even if all nodes are gone. Restores the master, then reconciles the rest per `kopsrox.ini`. With no argument it uses the latest snapshot; pass a name (from `etcd list`) to restore a specific one.

- **exec [command]** — runs a command on every node via the guest agent.

- **destroy** — destroys the cluster immediately, with no confirmation prompt. Workers are drained and removed first, then masters. The image template and utility node are left alone.

### k3s

- **export-token** — exports the cluster's k3s token to `<cluster_name>.k3stoken`. Required for restores; keep it safe.

- **kubeconfig** — exports the kubeconfig to `<cluster_name>.kubeconfig`, patched to point at the VIP instead of `127.0.0.1`.

- **check-config** — runs `k3s check-config` on the master and prints the output. The kopsrox kernel exposes `/proc/config.gz`, so this runs fully.

- **kubectl [cmd]** — runs kubectl on the master via the guest agent, for example: `./kopsrox.py k3s kubectl get events -A`.

- **reload-kubevip** — restarts the kube-vip daemonset.

### etcd

- **snapshot** — takes an etcd snapshot and uploads it to the configured S3 storage.

- **list** — lists this cluster's S3 snapshots with creation times and sizes in MB. Alias `etcd ls`.

- **prune** — deletes old snapshots according to the retention policy.

### node

- **utility** — creates a spare "utility" node (`-u1`): useful for testing and debugging.
- **terminal [hostname]** — connects to the node's serial console via `qm terminal`, with root autologin and no password required (Ctrl-O to exit).
- **ssh [hostname]** — connects to a node over SSH as the configured user (requires your SSH key in `kopsrox.ini`). Host-key checking is off and nothing is written to your `known_hosts`: kopsrox rebuilds nodes at fixed IPs, so their host keys legitimately change and a recorded key would refuse the next connection after a rebuild. Connections give up after 10s rather than hanging on an unreachable or half-booted node.
- **reboot [hostname]** — reboots the node via the guest agent and waits for it to come back (microvms reboot in about a second).
- **destroy [hostname]** — drains, removes, and deletes the node immediately, with no confirmation prompt.
- **k3s-uninstall [hostname]** — uninstalls k3s from the node, useful for experimenting with reinstalls.
- **rejoin-slave [hostname]** — reinstalls k3s on a master and rejoins it to the cluster.


**Why does kopsrox need its own kernel?**

Microvm guests boot a kernel supplied by the host and have no `/lib/modules`, so everything k3s needs (VXLAN for Flannel, veth, netfilter, ipset, BPF for cgroup v2, and more) must be compiled in. The stock pve-microvm kernel doesn't include these, so `dev/build-kopsrox-kernel.sh` builds one that does — a one-time step that takes roughly 10 minutes.

**How do I re-add the m1 master?**

Run `./kopsrox.py node k3s-uninstall <cluster>-m1`, then `node rejoin-slave <cluster>-m1`. If m1 held the VIP, kube-vip moves it automatically. This requires at least one other healthy master (masters = 3) — with a single master there is no other node to rejoin against, and `cluster restore` is the right tool instead.

## Acknowledgements

kopsrox is built on [pve-microvm](https://github.com/rcarmo/pve-microvm), [k3s](https://k3s.io), and [kube-vip](https://kube-vip.io/).

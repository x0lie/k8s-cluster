# Talos Patching

`task talos:generate-config` builds one machine config per node with `talosctl gen config`, using:

- `../cluster.env`: cluster-wide settings, including the Talos and Kubernetes versions
- `../nodes/${node-hostname}.env`: the node's IP and installer image. Each file here is a node
- `../talsecret.sops.yaml`: the cluster's secrets
- the patches in this directory

<https://docs.siderolabs.com/talos/v1.14/configure-your-talos-cluster/system-configuration/patching>

## Patch Directories

- `global/`: patches that are applied to every node
- `controller/`: patches that are applied to control plane nodes
- `${node-hostname}/`: patches that are applied to the node with the specified name

All nodes are control plane nodes. Adding a worker needs a change to `render-node` in `.taskfiles/talos/Taskfile.yaml`.

## Making Changes

1. `task talos:diff` shows what would change on each node, without applying it
2. `task talos:apply-node HOSTNAME=kube01` applies it to one node

To upgrade Talos, change `TALOS_VERSION` in `cluster.env`, then for each node run `task talos:upgrade-node HOSTNAME=kube01` followed by `task talos:apply-node HOSTNAME=kube01` since the upgrade doesn't update the node's stored config.

To upgrade Kubernetes, change `KUBERNETES_VERSION`, then run `task talos:upgrade-k8s` once. Don't run `apply-node` in between, because it would change that node's Kubernetes version too.

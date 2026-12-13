#!/bin/sh
set -eu
# Only fresh directories are exposed to the unprivileged test namespace.
TMPDIR=$(mktemp -d /mnt/disk1/.sg-transfer-XXXXXX)
trap 'rmdir "$TMPDIR"' EXIT
QA_SECOND_DISK=$(mktemp -d /mnt/disk2/.sg-transfer-XXXXXX)
trap 'rmdir "$TMPDIR" "$QA_SECOND_DISK"' EXIT
QA_PARENT_NS=$(readlink /proc/self/ns/mnt)
export TMPDIR QA_SECOND_DISK QA_PARENT_NS
df -T "$TMPDIR" "$QA_SECOND_DISK"
unshare --user --map-root-user --mount --propagation private /opt/grabber/venv/bin/python tests/file_transfer_check.py -v

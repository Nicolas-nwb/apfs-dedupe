#!/bin/zsh
# Exécute la suite complète sur un volume APFS jetable, jamais sur la source.

set -euo pipefail

project_dir=${0:A:h:h}
source_root=${1:?"Usage: $0 <chemin-source-git> [image-docker]"}
docker_image=${APFS_DEDUPE_DOCKER_IMAGE:-alpine:3.21}
work_dir=$(mktemp -d "${TMPDIR:-/tmp}/apfs-dedupe-integration.XXXXXX")
docker_work_dir=$(mktemp -d "${TMPDIR:-/tmp}/apfs-dedupe-docker.XXXXXX")
image_path="$work_dir/fixture.sparsebundle"
mount_path="$work_dir/mount"
mounted=0

cleanup() {
  if (( mounted )); then
    for attempt in {1..5}; do
      if hdiutil detach "$mount_path" >/dev/null 2>&1; then
        mounted=0
        break
      fi
      sleep 1
    done
  fi
  rm -rf "$docker_work_dir"
  if (( ! mounted )); then
    rm -rf "$work_dir"
  else
    print -u2 "Volume de test non détaché, conservation pour inspection : $mount_path"
  fi
}
trap cleanup EXIT INT TERM

cd "$project_dir"

if [[ ! -d "$source_root" ]]; then
  print -u2 "Source introuvable : $source_root"
  exit 2
fi

if ! git -C "$source_root" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  print -u2 "La source de test doit être un dépôt Git : $source_root"
  exit 2
fi

docker_endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}')
if [[ "$docker_endpoint" != unix://* ]]; then
  print -u2 "Endpoint Docker non local non pris en charge par ce test : $docker_endpoint"
  exit 2
fi
docker_socket=${docker_endpoint#unix://}
if ! curl --fail --silent --show-error --max-time 15 --unix-socket "$docker_socket" http://localhost/_ping >/dev/null; then
  print -u2 "Docker n'est pas joignable. Aucun test n'a été lancé."
  exit 2
fi

before_status=$(git -C "$source_root" status --porcelain=v1)
mkdir -p "$mount_path"
hdiutil create -quiet -size 1g -fs APFS -volname APFSDedupeFixture -type SPARSEBUNDLE "$image_path"
hdiutil attach -nobrowse -mountpoint "$mount_path" "$image_path" >/dev/null
mounted=1

APFS_DEDUPE_TEST_ROOT="$mount_path" \
APFS_DEDUPE_ASSERT_SPACE=1 \
APFS_DEDUPE_SOURCE_ROOT="$source_root" \
APFS_DEDUPE_DOCKER_IMAGE="$docker_image" \
APFS_DEDUPE_DOCKER_TEST_ROOT="$docker_work_dir" \
python3 -m unittest -v tests.test_apfs_dedupe

after_status=$(git -C "$source_root" status --porcelain=v1)
if [[ "$before_status" != "$after_status" ]]; then
  print -u2 "La source Git a changé pendant le test, échec."
  exit 1
fi

print "Intégration APFS terminée : source Git inchangée, volume jetable détaché au nettoyage."

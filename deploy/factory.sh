#!/bin/bash
# Turn the gadget factory on and off: build, start and stop its one container.
#
#   deploy/factory.sh build     build the controller image from this checkout
#   deploy/factory.sh start     start the factory (the container runs the scheduler)
#   deploy/factory.sh stop      stop it, and every agent and sandbox VM with it
#   deploy/factory.sh restart   stop, then start (after a build, to deploy a change)
#   deploy/factory.sh status    is it running, and which commit is it?
#   deploy/factory.sh logs      follow the scheduler's output
#   deploy/factory.sh ctl ARGS  run factoryctl inside the container, e.g.
#                               deploy/factory.sh ctl run-now
#
# Run as root on the host. Deploying a change to the factory is:
#   git pull && deploy/factory.sh build && deploy/factory.sh restart
#
# Settings below can be overridden from the environment, e.g.
#   FACTORY_SECRETS=/elsewhere deploy/factory.sh start
set -euo pipefail

# ── Settings ────────────────────────────────────────────────────────────────
# ${VAR:-default} means: $VAR if it's set, otherwise the default.
NAME=gadget-factory
IMAGE=localhost/gadget-factory:latest
# Plaintext secret files, one per secret (see SECRETS.md). Mounted writable:
# the controller saves the Claude login back there each time Claude Code
# refreshes it (the old one stops working when it does).
FACTORY_SECRETS="${FACTORY_SECRETS:-/root/middle-earth-gadget-secrets}"
# Run logs, the work queue, the sandbox base image, VM scratch space.
FACTORY_STATE="${FACTORY_STATE:-/usr/local/opt/gadget-factory}"
# Named podman volume holding the agent container image(s).
CONTAINERS_VOLUME=gadget-factory-containers

REPO="$(dirname "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")")"

die() { echo "factory.sh: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "run as root"

build() {
    local commit
    commit="$(git -C "$REPO" rev-parse --short HEAD)"
    # Refuse to build from uncommitted changes: the image should always be
    # a version of the repo that someone can look up.
    if [ -n "$(git -C "$REPO" status --porcelain -- . ':!service-repositories')" ]; then
        die "uncommitted changes in $REPO; commit or stash them first"
    fi
    podman build -t "$IMAGE" --build-arg FACTORY_COMMIT="$commit" \
        -f "$REPO/images/controller/Containerfile" "$REPO"
}

start() {
    [ -e /dev/kvm ] || die "/dev/kvm is missing; sandbox VMs need KVM"
    [ -d "$FACTORY_SECRETS" ] || die "secrets directory $FACTORY_SECRETS doesn't exist (see SECRETS.md)"
    mkdir -p "$FACTORY_STATE"
    if podman container exists "$NAME"; then
        podman rm -f "$NAME" >/dev/null
    fi
    # --privileged: needed for podman inside the container (agent containers)
    #   and gives it /dev/kvm for qemu. The controller is trusted code; the
    #   agents it starts are not, and never get these privileges.
    # --init: run a tiny init as process 1, which passes on stop signals and
    #   cleans up finished child processes (qemu, ssh, podman) for us.
    # --tz=local: schedule times in config/factory.toml are host local time.
    # --restart=unless-stopped: comes back after a host reboot, unless it
    #   was stopped on purpose (needs podman-restart.service enabled).
    # --shm-size: /dev/shm is where secrets are staged in memory.
    podman run -d --name "$NAME" --hostname "$NAME" \
        --privileged \
        --init \
        --tz=local \
        --restart=unless-stopped \
        --shm-size=256m \
        -v "$FACTORY_SECRETS:/secrets" \
        -v "$FACTORY_STATE:/state" \
        -v "$CONTAINERS_VOLUME:/var/lib/containers" \
        "$IMAGE"
    echo "factory started. Follow it with: $0 logs"
}

stop() {
    # Give a running agent session 60 seconds to be stopped cleanly.
    podman stop -t 60 "$NAME" >/dev/null 2>&1 || true
    podman rm -f "$NAME" >/dev/null 2>&1 || true
    echo "factory stopped."
}

case "${1:-}" in
    build)   build ;;
    start)   start ;;
    stop)    stop ;;
    restart) stop; start ;;
    status)
        if podman container exists "$NAME"; then
            podman inspect "$NAME" --format '{{.Name}}  {{.State.Status}} since {{.State.StartedAt}}  commit {{index .Config.Labels "factory.commit"}}'
        else
            echo "$NAME is not running"
        fi
        ;;
    logs)    podman logs -f "$NAME" ;;
    ctl)
        shift
        # -t (a terminal) only when we have one: interactive commands like
        # `ctl login` need it, and scripts or pipes can't provide it.
        if [ -t 0 ]; then
            podman exec -it "$NAME" factoryctl "$@"
        else
            podman exec -i "$NAME" factoryctl "$@"
        fi
        ;;
    *)       sed -n '2,15p' "$0"; exit 2 ;;
esac

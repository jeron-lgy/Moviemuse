# Executed through ssh from devtools.unraid; never stored as a host script.
set -euo pipefail
umask 077
root=/mnt/user/appdata/moviemuse-dev
name=moviemuse-dev
label=moviemuse.development=controller-v1
image=sha256:2deabd3ef330f1a110f04d87ccd3d4d5d05382e02f49845c389aae1a95cdf025
source_dir=$root/private/src
data=$root/private/data
media=$root/test-media
library=/mnt/user/media/moviemuse
resident=no
fail() { echo "$*" >&2; exit 1; }
ip -4 -o addr show | grep -F ' @CONSOLE_HOST@/' >/dev/null || fail "Unexpected host"
[[ $(realpath -m "$root") == "$root" && ! -L "$root" ]] || fail "Unexpected dev path"
docker image inspect "$image" >/dev/null || fail "Missing pinned development image"
id=$(docker ps -aq --no-trunc --filter "name=^/$name$")
if [[ -e "$root" ]]; then
    [[ -f "$root/.moviemuse-dev-v1" && $(stat -c %u "$root") == 0 ]] || fail "Unmanaged directory"
    for path in "$source_dir" "$data" "$media"; do
        [[ -d "$path" && $(realpath "$path") == "$path" ]] || fail "Unexpected dev directory"
    done
elif [[ -n "$id" ]]; then
    fail "Unmanaged container"
fi
if [[ -n "$id" ]]; then
    [[ $(docker inspect -f '{{.Image}} {{index .Config.Labels "moviemuse.development"}} {{.HostConfig.ReadonlyRootfs}}' "$id") == "$image controller-v1 true" ]] || fail "Unexpected container"
    [[ $(docker inspect -f '{{.Config.User}} {{.HostConfig.Privileged}} {{.HostConfig.NetworkMode}} {{json .HostConfig.PortBindings}}' "$id") == '99:100 false bridge {"18180/tcp":[{"HostIp":"@CONSOLE_HOST@","HostPort":"18197"}]}' ]] || fail "Unexpected dev runtime"
    mounts=$(docker inspect -f '{{range .Mounts}}{{println .Source .Destination .RW}}{{end}}' "$id" | sed '/^$/d' | sort)
    expected=("$source_dir /devsrc false" "$data /data true" "$media /sandbox true")
    if [[ $(docker inspect -f '{{index .Config.Labels "moviemuse.standard"}}' "$id") == resident-v1 ]]; then
        expected+=("$library /media/moviemuse true")
        resident=yes
    fi
    [[ "$mounts" == "$(printf '%s\n' "${expected[@]}" | sort)" ]] || fail "Unexpected mounts"
    running=$(docker inspect -f '{{.State.Running}}' "$id")
else
    running=false
fi
if [[ "$action" == share || "$action" == link ]]; then
    [[ "$running" == true && $(stat -c '%u:%a' "$root/private") == 0:700 ]] || fail "Development environment not ready"
    current=$(cat "$source_dir/active")
    [[ "$current" =~ ^[a-f0-9]{64}$ ]] || fail "Invalid active version"
    if [[ "$action" == share ]]; then
        for sub in "$media" "$media/input" "$media/output" "$media/trash"; do
            [[ -d "$sub" && $(realpath "$sub") == "$sub" && $(stat -c '%u:%g' "$sub") == 99:100 ]] || fail "Unexpected sandbox"
        done
        chmod 2770 "$media" "$media/input" "$media/output" "$media/trash"
        chgrp 100 "$root"
        chmod 750 "$root"
        exit
    fi
    exec docker exec -i -w "/devsrc/versions/$current" "$id" python -B -m devtools.unraid_link
fi
if [[ "$action" == login ]]; then
    [[ "$running" == true ]] || fail "Development container not running"
    exec docker exec "$id" cat /data/initial_admin_password.txt
fi
if [[ "$action" == read ]]; then
    if [[ -f "$source_dir/active" ]]; then
        current=$(cat "$source_dir/active")
        [[ "$current" =~ ^[a-f0-9]{64}$ ]] || fail "Invalid active version"
        cat "$source_dir/versions/$current/manifest.json"
    else
        echo '{}'
    fi
    exit
fi
[[ "$action" == apply || "$action" == resident ]] || fail "Unsupported action"
if [[ "$running" == false ]]; then
    [[ -z "$(ss -H -lnt 'sport = :18197')" ]] || fail "Port 18197 busy"
fi
if [[ ! -e "$root" ]]; then
    mkdir -m 700 "$root"
    mkdir -m 700 "$root/private"
    install -d -m 700 -o 99 -g 100 "$source_dir" "$data" "$media" "$media/input" "$media/output" "$media/trash"
    touch "$root/.moviemuse-dev-v1"
fi
exec 9>"$root/private/sync.lock"
flock -n 9 || fail "Another dev sync is active"
current=''
if [[ -f "$source_dir/active" ]]; then current=$(cat "$source_dir/active"); fi
[[ "$current" == "$previous" ]] || fail "Version changed; retry sync"
opts=(--pull never --read-only --user 99:100 --cap-drop ALL --security-opt no-new-privileges
      --memory 2g --pids-limit 192 --tmpfs /tmp:rw,nosuid,nodev,size=256m -e HOME=/tmp -e HF_HUB_OFFLINE=1)
if [[ "$action" == resident ]]; then
    [[ "$running" == true && "$current" == "$target" && "$current" =~ ^[a-f0-9]{64}$ ]] || fail "Version mismatch"
    [[ $resident == no ]] || exit 0
    for dir in "$library" "$library/downloads" "$library/library" "$library/processing/transcode"; do
        [[ -d "$dir" && $(realpath -e "$dir") == "$dir" && $(stat -c %u:%g "$dir") == 99:100 ]] || fail "Standard root mismatch"
    done
    [[ $(docker inspect -f '{{.State.Running}}' moviemuse-mdc-dev) == false ]]
    [[ $(docker inspect -f '{{.State.Running}}' mdc) == true ]]
    jq -e '.common.watcher_enabled and .common.link_mode==3 and (.common.target_overwrite_video|not)
        and (.common.move_failed_enabled|not) and (.wash.enabled|not) and .nfo.enabled
        and any(.common.watch_dirs[]; .path=="/media/moviemuse/library")' /mnt/user/appdata/mdc/config.json >/dev/null
    [[ "$(jq -r .phase "$data/.single-trial/standard.json")" == done && ! -f "$data/.single-trial/standard-online" ]]
    [[ -f "$source_dir/versions/$current/app/controller/subscriptions/standard_queue.py" ]]
    exec 8<"$root/private"
    flock -n 8 || fail "Standard runner busy"
    docker exec -w "/devsrc/versions/$current" "$id" python -B -c 'from pathlib import Path; from devtools.activity import jobs_busy; assert not jobs_busy(Path("/data"))'
    backup="$name-before-resident"
    ! docker container inspect "$backup" >/dev/null 2>&1 || fail "Backup name already used"
    old=$id
    docker stop -t 45 "$old" >/dev/null
    docker rename "$old" "$backup" || { docker start "$old"; exit 1; }
    id=""
    resident=yes
elif [[ "$previous" != "$target" ]]; then
    docker run --rm -i --network none "${opts[@]}" -v "$source_dir:/src" \
        "$image" python -B -c @INSTALLER@ "$previous" "$target"
fi
if [[ -z "$id" ]]; then
    restart=no
    if [[ $resident == yes ]]; then
        restart=unless-stopped
        opts+=(--label moviemuse.standard=resident-v1 --mount "type=bind,src=$library,dst=/media/moviemuse"
               -e MOVIEMUSE_STANDARD=1
               -e 'SUBTITLE_PROXY_PATH_MAP=/media/moviemuse/downloads=\\@CONSOLE_HOST@\media\moviemuse\downloads;/media/moviemuse/processing/transcode=\\@CONSOLE_HOST@\media\moviemuse\processing\transcode')
    fi
    docker run -d --name "$name" --label "$label" --init --restart="$restart" "${opts[@]}" \
        -p @CONSOLE_HOST@:18197:18180 -v "$source_dir:/devsrc:ro" -v "$data:/data" -v "$media:/sandbox" \
        -e APP_DATA_DIR=/data -e MEDIA_DIRS=/sandbox -e TRASH_DIR=/sandbox/trash -e UNRAID_MOUNT_ROOT= \
        -e CONSOLE_PUBLIC_URL=http://@CONSOLE_HOST@:18197 -e MOVIEMUSE_INSTANCE_ID=unraid-dev \
        -e POSTPROCESS_DOWNLOAD_DIR=/sandbox/input -e POSTPROCESS_OUTPUT_DIR=/sandbox/output \
        -w /devsrc "$image" bash -ec 'cd "versions/$(cat active)"; exec python -B -m devtools.unraid_server'
elif [[ "$running" == false ]]; then
    docker start "$id"
fi

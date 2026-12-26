# Development-only SSH peer. No media mounts until one explicit request has finished downloading.
set -euo pipefail
umask 077
dev=/mnt/user/appdata/moviemuse-dev
src=$dev/private/src
root=/mnt/user/media/moviemuse
sandbox=$dev/test-media
image=sha256:2deabd3ef330f1a110f04d87ccd3d4d5d05382e02f49845c389aae1a95cdf025
[[ $version =~ ^[a-f0-9]{64}$ && $(cat "$src/active") = "$version" && -f "$dev/.moviemuse-dev-v1" ]]
[[ $(docker inspect -f '{{.Image}} {{.State.Running}}' moviemuse-dev) = "$image true" ]]
[[ $(docker inspect -f '{{.State.Running}} {{.Config.User}} {{index .Config.Labels "moviemuse.development"}}' moviemuse-mdc-dev) = 'true 48199:100 mdc-v1' ]]
for dir in "$root" "$root/downloads" "$root/library" "$sandbox/input" "$sandbox/output" "$src/versions/$version"; do
    [[ $(realpath -e "$dir") = "$dir" && -d $dir ]]
done
[[ $(stat -c %u:%g:%a "$root/library") = 99:100:2750 ]]
jq -e '.common.link_mode==3 and .common.watcher_enabled and (.common.watch_dirs|length)==1
  and .common.watch_dirs[0].path=="/media/moviemuse/library" and (.common.target_overwrite_video|not)
  and (.wash.enabled|not) and (.webhook.enabled|not) and .nfo.enabled' "$dev/private/mdc-library/config.json" >/dev/null
exec 9<"$dev/private"
flock -n 9
control=(docker exec -i -e MOVIEMUSE_SUBSCRIPTION_PREVIEW=1 -w "/devsrc/versions/$version" moviemuse-dev python -B -u -c "$prog")
serve() {
    while [[ $(cat "$src/active") = "$version" ]]; do
        "${control[@]}" wait
        coproc peer {
            docker run -i --rm --network none --read-only --security-opt=no-new-privileges --cap-drop ALL \
                --user 99:100 -v "$src/versions/$version:/code:ro" -w /code \
                -v "$root:/media/moviemuse" -v "$sandbox/input:/sandbox/input" -v "$sandbox/output:/sandbox/output:ro" \
                "$image" python -B -u -c "$prog" files
        }
        pid=$peer_PID
        "${control[@]}" control <&"${peer[0]}" >&"${peer[1]}" || return 1
        wait "$pid"
    done
}
trap '' HUP
log=$(mktemp "$dev/private/standard-XXXXXXXX.log")
serve </dev/null >"$log" 2>&1 &
echo "标准库单项进程已启动，日志 $(basename "$log")"

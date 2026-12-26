# Ephemeral SSH launcher. Only the typed file protocol crosses the two processes.
set -euo pipefail
umask 077
number=$1 base=$2 library=$3 mode=$4 version=$5 profile=$6
dev=/mnt/user/appdata/moviemuse-dev
sandbox=$dev/test-media
src=$dev/private/src
image=sha256:2deabd3ef330f1a110f04d87ccd3d4d5d05382e02f49845c389aae1a95cdf025
[[ $number =~ ^MMPLAY-[0-9]{8}$ && $base =~ ^/media/moviemuse(-[a-z0-9]+)?$ ]]
[[ $mode = check || $mode = start ]]
[[ $profile = video || $profile = acceptance ]]
[[ $library = standard || $library = test ]]
[[ $version =~ ^[a-f0-9]{64}$ && $(cat "$src/active") = "$version" ]]
[[ $(docker inspect -f '{{.Image}} {{.State.Running}}' moviemuse-dev) = "$image true" ]]
root=/mnt/user$base
test_dir=/mnt/user/media/test/$number
download=$root/downloads/$number
for dir in "$sandbox/input" "$sandbox/output" "$root" "$root/downloads" "$root/library" \
           "$root/processing" "$root/trash" "$src/versions/$version"; do
    [[ $(realpath -e "$dir") = "$dir" && -d $dir ]]
done
if [[ $library = test ]]; then
    [[ $(realpath -e /mnt/user/media/test) = /mnt/user/media/test ]]
fi
if [[ $profile = acceptance ]]; then
    [[ $library = standard && $base = /media/moviemuse && -n $catalog ]]
    [[ $(stat -c %u:%g:%a "$root/library") = 99:100:2750 ]]
    mdc=moviemuse-mdc-dev
    conf=$dev/private/mdc-library
    mdc_image=sha256:3e7d95c376b490f3fe4a046147f021267b79b2b2bcb6e51888c660fab263cc92
    defaults=$dev/private/mdc/defaults.json
    check_catalog
    [[ $(docker inspect -f '{{.Image}}' "$mdc") = "$mdc_image" ]]
    [[ -f $conf/.moviemuse-mdc-dev && $(realpath -e "$conf/config.json") = "$conf/config.json" ]]
    [[ $(docker inspect -f '{{.State.Running}} {{.Config.User}} {{index .Config.Labels "moviemuse.development"}}' "$mdc") = 'true 48199:100 mdc-v1' ]]
    [[ $(docker inspect -f '{{range .Mounts}}{{.Source}}|{{.Destination}}{{println}}{{end}}' "$mdc" | sed '/^$/d' | sort) = "$(printf '%s\n' "$conf|/config" "$root/library|$base/library" | sort)" ]]
    jq -e '.common.watcher_enabled and .common.link_mode==3 and (.common.target_overwrite_video|not)
        and (.common.watch_dirs|length)==1 and .common.watch_dirs[0].path=="/media/moviemuse/library"
        and (.wash.enabled|not) and (.webhook.enabled|not) and .nfo.enabled
        and (.common.file_name_blacklist | index("MMPLAY-") != null)
        and .provider.configs.Javbus.base_url=="https://www.javbus.com"
        and ([.provider.configs|to_entries[]|select(.value.enabled)|.key]==["Javbus"])' "$conf/config.json" >/dev/null
    if [[ $mode = start ]]; then
        wav=$dev/private/$number.wav
        [[ $(realpath -e "$wav") = "$wav" && $(stat -c %u:%a:%h "$wav") = 99:600:1 ]]
    fi
fi
for fresh in "$download" "$root/library/$number" "$test_dir" "$sandbox/input/$number" "$sandbox/output/$number" "$dev/private/$number.log"; do
    [[ ! -e $fresh && ! -L $fresh ]]
done

run_trial() {
    set -euo pipefail
    opts=(--rm -i --network none --cap-drop ALL --security-opt=no-new-privileges --read-only
          --user 99:100 -w /code -v "$src/versions/$version:/code:ro" -v "$sandbox/output:/sandbox/output:ro")
    if [[ $mode = check ]]; then
        opts+=(-v "$root:$base:ro" -v "$sandbox/input:/sandbox/input:ro")
    else
        opts+=(-v "$root:$base" -v "$sandbox/input:/sandbox/input")
        if [[ $profile = acceptance ]]; then
            opts+=(-v "$wav:/speech.wav:ro")
        fi
        if [[ $library = test ]]; then
            mkdir -m 0755 "$test_dir"
            chown 99:100 "$test_dir"
            chmod 2750 "$test_dir"
            opts+=(-v "$test_dir:/media/test/$number")
        fi
    fi
    coproc peer {
        docker run "${opts[@]}" "$image" python -B -u -c "$prog" files "$number" "$base" "$library" "$mode" "$profile" |
        while IFS= read -r message; do
            if [[ $message = '"start-catalog"' ]]; then
                start_catalog
                echo '"catalog-ready"'
            elif [[ $message = '"stop-catalog"' ]]; then
                stop_catalog
            elif [[ $message = '"link-test"' ]]; then
                [[ $mode = start && $library = test ]]
                file=$download/$number.mp4
                [[ $(realpath -e "$file") = "$file" && -f $file && $(stat -c %h "$file") = 1 ]]
                [[ $(realpath -e "$test_dir") = "$test_dir" ]]
                ln -T -- "$file" "$test_dir/$number.mp4"
                echo '"linked"'
            else
                printf '%s\n' "$message"
            fi
        done
    }
    pid=$peer_PID
    docker exec -i -e MOVIEMUSE_SUBSCRIPTION_PREVIEW=1 -w "/devsrc/versions/$version" moviemuse-dev \
        python -B -u -c "$prog" control "$number" "$base" "$library" "$mode" "$profile" <&"${peer[0]}" >&"${peer[1]}"
    wait "$pid"
}
if [[ $mode = check ]]; then
    run_trial
else
    # Keep the single trial alive on Unraid while the Windows machine is off.
    exec 9<"$dev/private"
    flock -n 9
    set -C
    trap '' HUP
    run_trial </dev/null >"$dev/private/$number.log" 2>&1 &
fi

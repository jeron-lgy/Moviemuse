# Only invoked after the file peer reserved this previously absent directory.
# The resident scraper excludes MMPLAY-. Its config, network and history are
# never attached to the temporary scraper or to the catalog.
check_catalog() {
    [[ $(realpath -e "$defaults") = "$defaults" && $(sha256sum "$defaults" | cut -c1-64) = c663a26a26d56b8ab38e55c331f60e32117ec881fb751bf7192752935e660cc1 ]]
    [[ $(docker image inspect -f '{{.Id}}' "$mdc_image") = "$mdc_image" ]]
}

stop_catalog() {
    if [[ -n ${scraper_id:-} ]]; then
        docker stop -t 5 "$scraper_id" >/dev/null
        scraper_id=
    fi
    if [[ -n ${catalog_id:-} ]]; then
        docker stop -t 1 "$catalog_id" >/dev/null 2>&1 || true
        catalog_id=
    fi
}

start_catalog() {
    local fresh_dir=$root/library/$number
    local dest=$base/library
    [[ $mode = start && $profile = acceptance && $library = standard && -z ${catalog_id:-} ]]
    [[ $(realpath -e "$fresh_dir") = "$fresh_dir" && -z $(ls -A "$fresh_dir") ]]
    [[ $(stat -c %u:%g:%a "$fresh_dir") = 99:100:2750 ]]
    local recipe
    # Select only local scraper options. No credentials or outbound requests.
    check_catalog
    recipe=$(jq -c --arg root "$dest" '
        .common |= (. + {
         target_folder:"/config/unused", target_folder_metadata:null,link_mode:3,
         watcher_enabled:true, watcher_kind:1,
         watch_dirs:[{path:$root,config_override:null,wash_mode:"follow_global",wash_profile_id:null}],
         target_overwrite_video:false,target_overwrite_pic:false,
         move_failed_enabled:false,move_failed_by_category:false,
         delete_empty_parent_after_move:false,delete_by_size:false,delete_by_ext:false,delete_by_name:false,
         delete_metadata_folder_when_failed:false,file_size_filter:1048576,file_ext_filter:["mp4","mkv"]
        }) |
        .naming |= (. + {file:"{number}",folder:"{number}",title:"{number} {title}",suffix:"",image_with_prefix:false}) |
        .wash.enabled=false | .watermark.enabled=false | .webhook.enabled=false | .actress.enabled=false |
        .metadata |= (. + {auto_translate_outline:false,auto_translate_title:false,flaresolverr:"",use_title_from_sehuatang:false}) |
        .nfo |= (. + {enabled:true,enable_website:false,enable_trailer:false,enable_cover:false,enable_poster:false}) |
        .download |= (. + {poster:true,thumb:true,fanart:true,extra_fanarts:false,extra_fanarts_behind_scenes:false,trailer:false,translate_foreign_subtitles:false}) |
        .download.subtitle_sources |= map(.enabled=false) |
        .system.scrape_thread_count=1 |
        .nfo.enable_customrating=false | .nfo.enable_mpaa=false |
        .provider.priorities_user_modified=true |
        .provider.configs |= with_entries(.value.enabled=(.key=="Javbus")) |
        .provider.configs.Javbus.base_url="http://127.0.0.1:19172" |
        .provider.priorities.jav_censored=["Javbus"] |
        .provider.priorities.by_fields |= map_values(["Javbus"]) |
        .provider.default_retry_times=0 | .proxy.proxy=""
    ' "$defaults")
    local common=(--rm -d --cap-drop ALL --security-opt no-new-privileges --read-only --pids-limit 256
                  --label "moviemuse.development=$number")
    catalog_id=$(docker run "${common[@]}" --network none --user 99:100 \
        --name "moviemuse-catalog-$number" "$image" python -B -u -c "$catalog")
    [[ $catalog_id =~ ^[a-f0-9]{64}$ ]]
    trap 'stop_catalog' EXIT
    for _ in {1..15}; do
        if docker logs "$catalog_id" 2>&1 | grep -q '^catalog ready'; then break; fi
        sleep 1
    done
    docker logs "$catalog_id" 2>&1 | grep -q '^catalog ready'
    scraper_id=$(docker run "${common[@]}" -e MOVIEMUSE_FIXTURE="$recipe" --network="container:$catalog_id" \
        --name "moviemuse-scrape-$number" --user 48199:100 --memory 1024m \
        -e PUID=48199 -e PGID=100 -e TZ=Asia/Shanghai -e UMASK=0027 \
        --tmpfs /config:rw,size=128m,uid=48199,gid=100,mode=0700 --tmpfs /tmp:rw,size=32m,mode=1777 \
        --mount "type=bind,src=$fresh_dir,dst=$dest" --entrypoint /bin/sh "$mdc_image" \
        -c 'umask 077; printf "%s\n" "$MOVIEMUSE_FIXTURE" > /config/config.json && unset MOVIEMUSE_FIXTURE && exec /usr/local/bin/entrypoint.sh')
    [[ $scraper_id =~ ^[a-f0-9]{64}$ ]]
    for _ in {1..40}; do
        if docker logs "$scraper_id" 2>&1 | grep -F "$dest" | grep -q '监控器启动成功'; then return; fi
        sleep 1
    done
    echo '单片 MDC-NG 未就绪' >&2
    return 1
}

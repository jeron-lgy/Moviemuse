"""Metadata source identifiers, listing URLs and cache durations."""

from __future__ import annotations

import os


DMM_MAKER_LIST_URLS = {
    "s1 no.1 style": [
        "https://www.dmm.co.jp/mono/dvd/-/list/=/article=maker/id=3152/sort=date/",
        "https://www.dmm.co.jp/mono/dvd/-/list/=/article=maker/id=3152/list_type=reserve/sort=date/",
    ],
    "prestige": [
        "https://www.dmm.co.jp/mono/dvd/-/list/=/article=maker/id=40136/sort=date/",
        "https://www.dmm.co.jp/mono/dvd/-/list/=/article=maker/id=40136/list_type=reserve/sort=date/",
    ],
    "idea pocket": [
        "https://www.dmm.co.jp/mono/dvd/-/list/=/article=maker/id=1219/sort=date/",
        "https://www.dmm.co.jp/mono/dvd/-/list/=/article=maker/id=1219/list_type=reserve/sort=date/",
    ],
    "madonna": [
        "https://www.dmm.co.jp/mono/dvd/-/list/=/article=maker/id=2661/sort=date/",
        "https://www.dmm.co.jp/mono/dvd/-/list/=/article=maker/id=2661/list_type=reserve/sort=date/",
    ],
    "sod create": [
        "https://www.dmm.co.jp/mono/dvd/-/list/=/article=maker/id=45276/sort=date/",
        "https://www.dmm.co.jp/mono/dvd/-/list/=/article=maker/id=45276/list_type=reserve/sort=date/",
    ],
}

DMM_MAKER_ALIASES = {
    "s1 no.1 style": ("s1", "s1 no.1 style", "エスワン", "エスワン ナンバーワンスタイル"),
    "prestige": ("prestige", "プレステージ"),
    "idea pocket": ("idea pocket", "ideapocket", "アイデアポケット"),
    "madonna": ("madonna", "マドンナ"),
    "sod create": ("sod create", "sodクリエイト", "sodクリエイト"),
}

DMM_MAKER_SEARCH_TERMS = {
    "s1 no.1 style": ("S1 NO.1 STYLE",),
    "prestige": ("PRESTIGE",),
    "idea pocket": ("IDEA POCKET",),
    "madonna": ("Madonna",),
    "sod create": ("SODクリエイト", "SOD Create"),
}

DMM_MAKER_PRIMARY_LABELS = {
    "s1 no.1 style": ("S1 NO.1 STYLE",),
    "prestige": ("ABSOLUTELY FANTASIA",),
    "idea pocket": ("ティッシュ",),
    "madonna": ("Madonna",),
    "sod create": ("SODSTAR",),
}

JAVLIBRARY_ACTOR_IDS = {
    "涼森れむ": "aeqfy",
    "桜空もも": "aemco",
    "野々浦暖": "aesse",
}

JAVLIBRARY_MAKER_URLS = {
    "s1 no.1 style": [
        "https://www.javlibrary.com/cn/vl_label.php?l=bvla",
        "https://www.javlibrary.com/cn/vl_maker.php?m=arlq",
    ],
    "idea pocket": [
        "https://www.javlibrary.com/cn/vl_label.php?l=buwq",
        "https://www.javlibrary.com/cn/vl_maker.php?m=aq4q",
    ],
    "madonna": [
        "https://www.javlibrary.com/cn/vl_label.php?l=bvkq",
        "https://www.javlibrary.com/cn/vl_maker.php?m=aqsa",
    ],
    "prestige": [
        "https://www.javlibrary.com/cn/vl_label.php?l=aqmuc",
        "https://www.javlibrary.com/cn/vl_maker.php?m=aa",
    ],
    "sod create": [
        "https://www.javlibrary.com/cn/vl_label.php?l=defa",
        "https://www.javlibrary.com/cn/vl_maker.php?m=oq",
    ],
}

METADATA_SEARCH_TTL = int(os.getenv("SUBSCRIPTION_METADATA_SEARCH_TTL_SECONDS", "21600"))
METADATA_ACTRESS_AVS_TTL = int(os.getenv("SUBSCRIPTION_METADATA_ACTRESS_AVS_TTL_SECONDS", "21600"))
METADATA_JAVLIBRARY_LIST_TTL = int(os.getenv("SUBSCRIPTION_JAVLIBRARY_LIST_TTL_SECONDS", "43200"))
METADATA_JAVLIBRARY_MAP_TTL = int(os.getenv("SUBSCRIPTION_JAVLIBRARY_MAP_TTL_SECONDS", "2592000"))
METADATA_PROFILE_TTL = int(os.getenv("SUBSCRIPTION_METADATA_PROFILE_TTL_SECONDS", "604800"))
METADATA_LISTING_TTL = int(os.getenv("SUBSCRIPTION_METADATA_LISTING_TTL_SECONDS", "43200"))
METADATA_MAKER_LISTING_TTL = int(os.getenv("SUBSCRIPTION_MAKER_LISTING_TTL_SECONDS", "21600"))
METADATA_DMM_RANKING_TTL = int(os.getenv("SUBSCRIPTION_DMM_RANKING_TTL_SECONDS", "172800"))
MAKER_REFRESH_PREWARM_LIMIT = int(os.getenv("SUBSCRIPTION_MAKER_REFRESH_PREWARM_LIMIT", "60"))
MAKER_REFRESH_COVER_PREWARM_LIMIT = int(os.getenv("SUBSCRIPTION_MAKER_REFRESH_COVER_PREWARM_LIMIT", "28"))

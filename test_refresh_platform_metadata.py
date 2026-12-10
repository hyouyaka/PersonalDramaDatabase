import unittest
from copy import deepcopy
from unittest.mock import Mock, patch

import refresh_platform_metadata
import platform_sync


@patch.dict(refresh_platform_metadata.ARCHIVE_ENABLED, {"missevan": False})
class Missevan403FallbackTests(unittest.TestCase):
    @staticmethod
    def http_error(status: int) -> Exception:
        exc = ValueError(f"HTTP {status}")
        exc.response = Mock(status_code=status)
        return exc

    def test_four_403s_keep_metadata_and_cached_watchcount(self) -> None:
        store = {"100": {"dramaId": 100, "title": "伪风控剧"}}
        archive = {"version": 1, "platform": "missevan", "records": {}}
        cache = {
            "_meta": {},
            "counts": {"100": {"name": "旧名称", "view_count": 123}},
        }
        requester = Mock()
        requester.request_json.side_effect = [self.http_error(403) for _ in range(4)]
        requester.request_count = 4
        requester.last_backoff_seconds = 0

        with (
            patch.object(refresh_platform_metadata, "load_json", side_effect=[store, archive]),
            patch.object(refresh_platform_metadata, "load_cache", return_value=cache),
            patch.object(refresh_platform_metadata, "MissevanRequester", return_value=requester),
            patch.object(refresh_platform_metadata, "ARCHIVE_RETRY_DELAYS", (0, 0, 0)),
            patch.object(refresh_platform_metadata, "apply_local_archive_candidates") as archive_node,
            patch.object(refresh_platform_metadata, "remove_missevan_node") as remove_node,
            patch.object(refresh_platform_metadata, "save_missevan_store"),
            patch.object(refresh_platform_metadata, "save_json"),
            patch.object(refresh_platform_metadata, "save_cache"),
            patch("builtins.print"),
        ):
            stats = refresh_platform_metadata.refresh_missevan()

        self.assertEqual(requester.request_json.call_count, 4)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["archived"], 0)
        self.assertEqual(cache["counts"]["100"]["view_count"], 123)
        self.assertEqual(cache["counts"]["100"]["name"], "旧名称")
        self.assertIn("100", store)
        archive_node.assert_not_called()
        remove_node.assert_not_called()

    def test_dramaid_error_recovers_only_the_playback_count(self) -> None:
        node = {"dramaId": 100, "title": "活跃作品", "soundIds": ["101"]}
        store = {"100": node.copy()}
        cache = {"_meta": {}, "counts": {}}
        requester = Mock(request_count=2, last_backoff_seconds=0)
        requester.request_json.side_effect = [
            self.http_error(404),
            {"info": {"drama": {"id": 100, "name": "备用接口名称", "view_count": "500"}}},
        ]
        with (
            patch.object(refresh_platform_metadata, "load_json", return_value=store),
            patch.object(platform_sync, "load_json", return_value=[100]),
            patch.object(refresh_platform_metadata, "load_cache", return_value=cache),
            patch.object(refresh_platform_metadata, "MissevanRequester", return_value=requester),
            patch.object(refresh_platform_metadata, "save_missevan_store"),
            patch.object(refresh_platform_metadata, "save_cache"),
            patch("builtins.print"),
        ):
            stats = refresh_platform_metadata.refresh_missevan()

        self.assertEqual(stats["processed"], 0)
        self.assertEqual(stats["count_entries_updated"], 1)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(store, {"100": node})
        self.assertEqual(cache["counts"]["100"]["name"], "活跃作品")
        self.assertEqual(cache["counts"]["100"]["view_count"], 500)
        requester.request_json.assert_called_with("https://www.missevan.com/dramaapi/getdramabysound?sound_id=101")

    def test_later_drama_gets_first_request_before_prior_drama_retry(self) -> None:
        store = {
            "100": {"dramaId": 100, "title": "伪风控剧", "fallbackCvNames": ["主役未知"], "type": 3},
            "101": {"dramaId": 101, "title": "正常剧", "fallbackCvNames": ["主役未知"], "type": 3},
        }
        archive = {"version": 1, "platform": "missevan", "records": {}}
        cache = {
            "_meta": {},
            "counts": {
                "100": {"name": "伪风控剧", "view_count": 123},
                "101": {"name": "正常剧", "view_count": 456},
            },
        }
        requester = Mock()
        requester.request_json.side_effect = [
            self.http_error(403),
            {"info": {"drama": {"id": 101, "name": "正常剧", "catalog": 89, "view_count": 456}}},
            self.http_error(403),
            self.http_error(403),
            self.http_error(403),
        ]
        requester.request_count = 5
        requester.last_backoff_seconds = 0

        with (
            patch.object(refresh_platform_metadata, "load_json", side_effect=[store, archive]),
            patch.object(refresh_platform_metadata, "load_cache", return_value=cache),
            patch.object(refresh_platform_metadata, "MissevanRequester", return_value=requester),
            patch.object(refresh_platform_metadata, "ARCHIVE_RETRY_DELAYS", (0, 0, 0)),
            patch.object(refresh_platform_metadata, "save_missevan_store"),
            patch.object(refresh_platform_metadata, "save_json"),
            patch.object(refresh_platform_metadata, "save_cache"),
            patch("builtins.print"),
        ):
            stats = refresh_platform_metadata.refresh_missevan()

        request_ids = [call.args[0].split("drama_id=")[1] for call in requester.request_json.call_args_list]
        self.assertEqual(request_ids, ["100", "101", "100", "100", "100"])
        self.assertEqual(stats["processed"], 1)
        self.assertEqual(stats["failed"], 1)


class MissevanPvMainCvRegressionTests(unittest.TestCase):
    def test_96920_pv_refresh_preserves_all_four_main_cvs(self) -> None:
        cast = [
            (4084, "三石", "温青", 1),
            (3349, "赵成晨", "云霁", 1),
            (3790, "史泽鲲", "宋遥临", 1),
            (3363, "刘一鸣", "沈翊", 1),
            (4940, "余昊威", "旁白", 2),
        ]
        cvs = [{"cv_info": {"id": cv_id, "name": name}, "character": role, "main": main}
               for cv_id, name, role, main in cast]
        for create_time in ("", "2026.10"):
            with self.subTest(create_time=create_time):
                store = {"96920": {
                    "dramaId": 96920, "title": "当我被迫剖丹后", "type": 4,
                    "createTime": create_time, "maincvs": [4084, 3349],
                    "cvnames": {"4084": "三石", "3349": "赵成晨"},
                }}
                requester = Mock(request_count=2, last_backoff_seconds=0)
                requester.request_json.side_effect = [
                    {"info": {
                        "drama": {"id": 96920, "name": "当我被迫剖丹后", "catalog": 93},
                        "cvs": cvs,
                        "episodes": {"episode": [{
                            "sound_id": 13840641, "soundstr": "《当我被迫剖丹后》| 概念PV",
                            "name": "【PV】",
                        }]},
                    }},
                    {"info": {"drama": {"id": 96920}, "cvs": cvs}},
                ]
                with (
                    patch.object(refresh_platform_metadata, "load_json", side_effect=[store, {}]),
                    patch.object(refresh_platform_metadata, "MissevanRequester", return_value=requester),
                    patch.object(refresh_platform_metadata, "_get_missevan_cv_name_map", return_value={}),
                    patch.object(refresh_platform_metadata, "save_missevan_store") as save_store,
                    patch.object(refresh_platform_metadata, "save_json"),
                    patch.object(refresh_platform_metadata, "fetch_missevan_episode_intro_rows") as intro,
                    patch("builtins.print"),
                ):
                    stats = refresh_platform_metadata.refresh_missevan(
                        target_drama_ids={"96920"}, force=True, update_counts=False,
                    )

                self.assertEqual(stats["processed"], 1)
                self.assertEqual(requester.request_json.call_count, 2)
                self.assertEqual(requester.request_json.call_args.args[0],
                                 "https://www.missevan.com/dramaapi/getdramabysound?sound_id=13840641")
                self.assertEqual(store["96920"]["maincvs"], [4084, 3349, 3790, 3363])
                self.assertEqual(store["96920"]["cvnames"],
                                 {str(cv_id): name for cv_id, name, _, main in cast if main == 1})
                self.assertEqual(store["96920"]["cvroles"],
                                 {str(cv_id): role for cv_id, _, role, main in cast if main == 1})
                self.assertEqual(save_store.call_args.args[1]["96920"]["maincvs"],
                                 [4084, 3349, 3790, 3363])
                intro.assert_not_called()


class MissevanIdentityAndMainCvTests(unittest.TestCase):
    @staticmethod
    def cvs(rows):
        return [{"cv_info": {"id": cv_id, "name": name}, "character": role, "main": main}
                for cv_id, name, role, main in rows]

    def refresh(self, store, payloads, *, raises=False, failed=False, intro_rows=None):
        drama_id = next(iter(store))
        cache = {"_meta": {}, "counts": {drama_id: {"name": "原记录", "view_count": 123}}}
        requester = Mock(request_count=len(payloads), last_backoff_seconds=0)
        requester.request_json.side_effect = payloads
        with (
            patch.object(refresh_platform_metadata, "load_json", side_effect=[store, {}]),
            patch.object(refresh_platform_metadata, "load_cache", return_value=cache),
            patch.object(refresh_platform_metadata, "MissevanRequester", return_value=requester),
            patch.object(refresh_platform_metadata, "_get_missevan_cv_name_map", return_value={}),
            patch.object(refresh_platform_metadata, "load_combined_map", return_value={}),
            patch.object(refresh_platform_metadata, "save_combined_map"),
            patch.object(refresh_platform_metadata, "save_missevan_store") as save_store,
            patch.object(refresh_platform_metadata, "save_json"),
            patch.object(refresh_platform_metadata, "save_cache"),
            patch.object(refresh_platform_metadata, "apply_local_archive_candidates") as archive,
            patch.object(refresh_platform_metadata, "fetch_missevan_episode_intro_rows",
                         return_value=intro_rows or []) as intro,
            patch.object(refresh_platform_metadata, "search_missevan_cv",
                         side_effect=AssertionError("Unexpected CV search")),
            patch("builtins.print"),
        ):
            if raises:
                with self.assertRaisesRegex(RuntimeError, "ResponseDramaMismatch"):
                    refresh_platform_metadata.refresh_missevan(target_drama_ids={drama_id})
            else:
                stats = refresh_platform_metadata.refresh_missevan(target_drama_ids={drama_id})
                self.assertEqual(stats["processed"], 0 if failed else 1)
                if failed:
                    self.assertEqual(stats["failed"], 1)
        archive.assert_not_called()
        return requester, cache, save_store, intro

    def test_41163_merges_all_previews_and_first_episode_in_all_genres(self):
        cast = {
            929: ("谢添天", "司马懿"), 936: ("吴磊", "曹操"), 1111: ("斑马", "刘协"),
            928: ("沈磊", "荀彧"), 2431: ("杨天翔", "孙权"), 1013: ("阿杰", "周瑜"),
            1019: ("季冠霖", "孙尚香"), 942: ("夏磊", "诸葛亮"), 1025: ("赵岭", "刘备"),
            3058: ("赵乾景", "曹丕"), 1183: ("苏尚卿", "曹植"), 1417: ("彭尧", "关羽"),
            1040: ("赵毅", "张飞"), 3349: ("赵成晨", "吕蒙"),
            632: ("山新", "小乔"), 2723: ("刘琮", "夏侯惇"),
        }
        preview_ids = list(cast)[:12]
        first_ids = [929, 942, 1040, 1025, 1013, 3349, 632, 936, 2723, 1111]

        def entries(ids):
            return self.cvs([(i, *cast[i], 1) for i in ids])

        for genre in (3, 4, 6):
            with self.subTest(genre=genre):
                store = {"41163": {"dramaId": 41163, "title": "三分星野 第二季",
                                   "type": genre, "createTime": "2021.10", "maincvs": first_ids[:]}}
                payloads = [
                    {"info": {"drama": {"id": 41163, "name": "三分星野 第二季", "catalog": 89},
                              "cvs": entries(list(cast)), "episodes": {"episode": [
                                  {"sound_id": 3971646, "soundstr": "剧情先导PV"},
                                  {"sound_id": 3971647, "soundstr": "预告二"},
                                  {"sound_id": 4000000, "soundstr": "前采①"},
                                  {"sound_id": 4067809, "soundstr": "第一集"},
                              ]}}},
                    {"info": {"drama": {"id": "41163"}, "cvs": entries(preview_ids)}},
                    {"info": {"drama": {"id": 41163}, "cvs": entries([929, 936, 929])}},
                    {"info": {"drama": {"id": 41163}, "cvs": entries(first_ids)
                              + self.cvs([(999, "非主役", "旁白", 2)])}},
                ]
                requester, _cache, saved, intro = self.refresh(store, payloads)
                node = store["41163"]
                self.assertEqual(node["maincvs"], list(cast))
                self.assertEqual(node["cvnames"], {str(i): name for i, (name, _) in cast.items()})
                self.assertEqual(node["cvroles"], {str(i): role for i, (_, role) in cast.items()})
                self.assertEqual(saved.call_args.args[1]["41163"]["maincvs"], list(cast))
                self.assertEqual([c.args[0] for c in requester.request_json.call_args_list], [
                    "https://www.missevan.com/dramaapi/getdrama?drama_id=41163",
                    "https://www.missevan.com/dramaapi/getdramabysound?sound_id=3971646",
                    "https://www.missevan.com/dramaapi/getdramabysound?sound_id=3971647",
                    "https://www.missevan.com/dramaapi/getdramabysound?sound_id=4067809",
                ])
                intro.assert_not_called()

    def test_missing_or_wrong_detail_preview_or_first_episode_id_preserves_record(self):
        cvs = self.cvs([(21, "主役甲", "角色甲", 1), (22, "主役乙", "角色乙", 1)])
        for stage in range(4):
            for returned_id in (None, 15326):
                with self.subTest(stage=stage, returned_id=returned_id):
                    store = {"100": {"dramaId": 100, "title": "原剧", "type": 4,
                                     "createTime": "2026.01", "maincvs": [21, 22],
                                     "cvnames": {"21": "主役甲", "22": "主役乙"},
                                     "cvroles": {"21": "角色甲", "22": "角色乙"}}}
                    original = deepcopy(store)
                    payloads = [
                        {"info": {"drama": {"id": 100, "name": "目标剧", "catalog": 89},
                                  "cvs": cvs, "episodes": {"episode": [
                                      {"sound_id": 11, "soundstr": "预告"},
                                      {"sound_id": 13, "soundstr": "预告二"},
                                      {"sound_id": 12, "soundstr": "第一集"},
                                  ]}}},
                        {"info": {"drama": {"id": 100}, "cvs": cvs}},
                        {"info": {"drama": {"id": 100}, "cvs": cvs}},
                        {"info": {"drama": {"id": 100}, "cvs": cvs}},
                    ]
                    if returned_id is None:
                        payloads[stage]["info"]["drama"].pop("id")
                    else:
                        payloads[stage]["info"]["drama"]["id"] = returned_id
                    requester, cache, saved, intro = self.refresh(store, payloads, raises=stage > 0, failed=stage == 0)
                    self.assertEqual(store, original)
                    self.assertEqual(cache["counts"]["100"], {"name": "原记录", "view_count": 123})
                    self.assertEqual(saved.call_args.args[1], original)
                    self.assertEqual(requester.request_json.call_count, stage + 1)
                    intro.assert_not_called()

    def test_first_sound_reused_for_date_and_main_cvs_without_duplicate_request(self):
        store = {"100": {"dramaId": 100, "title": "目标剧", "type": 4, "createTime": ""}}
        cvs = self.cvs([(21, "甲", "角色甲", 1), (22, "乙", "角色乙", 1)])
        requester, _cache, _saved, intro = self.refresh(store, [
            {"info": {"drama": {"id": 100, "name": "目标剧", "catalog": 89},
                      "cvs": cvs, "episodes": {"episode": [{"sound_id": 12, "soundstr": "第一集"}]}}},
            {"info": {"drama": {"id": 100}, "cvs": cvs}},
        ])
        self.assertEqual(requester.request_json.call_count, 2)
        self.assertEqual(store["100"]["maincvs"], [21, 22])
        intro.assert_not_called()

    def test_intro_fallback_ignores_sounds_outside_validated_drama(self):
        store = {"100": {"dramaId": 100, "title": "目标剧", "type": 4, "createTime": "2026.01"}}
        requester, _cache, _saved, intro = self.refresh(store, [
            {"info": {"drama": {"id": 100, "name": "目标剧", "catalog": 89},
                      "episodes": {"episode": [{"sound_id": 11, "soundstr": "普通内容"}]}}},
        ], intro_rows=[{"sound_id": 99, "title": "声展 · 外剧角色",
                        "intro": "<p>CAST</p><p>外剧角色：外剧CV</p>"}])
        self.assertEqual(store["100"]["maincvs"], [])
        self.assertEqual(requester.request_json.call_count, 1)
        intro.assert_called_once()


class FirstEpisodeMonthTests(unittest.TestCase):
    def test_explicit_first_episode_beats_earlier_unnumbered_candidate(self) -> None:
        entries = [
            {"setTitle": "独立标题正片", "setNo": 1, "createTime": 1767225600000},
            {"setTitle": "EP01", "setNo": 2, "createTime": 1769904000000},
        ]

        result = platform_sync.pick_first_episode_month(
            entries,
            title_key="setTitle",
            time_key="createTime",
            milliseconds=True,
        )

        self.assertEqual(result, "2026.02")

    def test_unnumbered_first_content_is_inferred_after_promos(self) -> None:
        entries = [
            {"setTitle": "系列预热片", "setNo": 1, "createTime": 1696118400000},
            {"setTitle": "先导预告", "setNo": 2, "createTime": 1696204800000},
            {"setTitle": "《晓歌天下》之《空空》", "setNo": 3, "createTime": 1698796800000},
        ]

        result = platform_sync.pick_first_episode_month(
            entries,
            title_key="setTitle",
            time_key="createTime",
            milliseconds=True,
        )

        self.assertEqual(result, "2023.11")

    def test_only_non_main_material_remains_empty(self) -> None:
        entries = [
            {"name": "PV", "order": 1, "create_time": 1767225600},
            {"name": "主题曲", "order": 2, "create_time": 1767312000},
            {"name": "生日福利", "order": 3, "create_time": 1767398400},
        ]

        result = platform_sync.pick_first_episode_month(
            entries,
            title_key="name",
            time_key="create_time",
            milliseconds=False,
        )

        self.assertEqual(result, "")

    def test_numbered_extras_do_not_match_first_episode(self) -> None:
        for title in ("幕后企划①", "倒计时1天", "花絮01", "小剧场1", "雪饼日记1.0", "郑郑视角01"):
            with self.subTest(title=title):
                self.assertFalse(platform_sync.match_first_episode(title))

    def test_supported_first_episode_variants(self) -> None:
        for title in ("第一集", "第1期", "EP01", "E01", "Episode 1", "S02E01", "01 癖好", "上集"):
            with self.subTest(title=title):
                self.assertTrue(platform_sync.match_first_episode(title))


class ManboAuthorTests(unittest.TestCase):
    def test_source_prefix_is_removed_from_author_credit(self) -> None:
        for source, author in (("长佩阅读", "二弯月"), ("克拉有读", "秋小天"),
                               ("椿和文化", "夏星倦"), ("椿和文化", "陆渔"),
                               ("椿和文化", "关山月明")):
            for separator in ("", " ", "　"):
                for credit in ("原著", "原作"):
                    desc = f"{source}{separator}{author}{credit}，广播剧《测试》。"
                    with self.subTest(desc=desc):
                        self.assertEqual(refresh_platform_metadata.extract_manbo_author(desc), author)

    def test_existing_author_is_preserved_without_extracting_description(self) -> None:
        for author in ("手写作者", "  手写作者  "):
            for desc in ("其他作者原著", "没有作者署名"):
                with self.subTest(author=author, desc=desc):
                    record = {"dramaId": "200", "author": author}
                    with patch.object(refresh_platform_metadata, "extract_manbo_author") as extract:
                        updated = refresh_platform_metadata.build_manbo_record(record, {"data": {"desc": desc}})
                    self.assertEqual(updated["author"], author)
                    self.assertEqual(record["author"], author)
                    extract.assert_not_called()

    def test_empty_author_is_backfilled_from_description(self) -> None:
        for record in ({"dramaId": "200"}, {"dramaId": "200", "author": ""},
                       {"dramaId": "200", "author": None}, {"dramaId": "200", "author": " \n "}):
            with self.subTest(record=record):
                updated = refresh_platform_metadata.build_manbo_record(
                    record, {"data": {"desc": "长佩文学 清明谷雨原作"}},
                )
                self.assertEqual(updated["author"], "清明谷雨")

    def test_empty_author_without_credit_remains_empty(self) -> None:
        updated = refresh_platform_metadata.build_manbo_record(
            {"dramaId": "200", "author": None}, {"data": {"desc": "欢迎收听"}},
        )
        self.assertEqual(updated["author"], "")

    def test_narrative_original_work_context_does_not_override_credit_line(self) -> None:
        desc = (
            "步惊都发现这个人正是原著中的死对头魔尊秋慕白！\n"
            "久之工作室出品，鹿从今夜白原著，修仙广播剧《师尊大号小号都想攻我》。"
        )

        self.assertEqual(refresh_platform_metadata.extract_manbo_author(desc), "鹿从今夜白")

    def test_regular_author_credit_is_unchanged(self) -> None:
        self.assertEqual(
            refresh_platform_metadata.extract_manbo_author("罗贯中原著，漫播出品。"),
            "罗贯中",
        )

    def test_author_credit_before_chinese_audio_drama_text_is_preserved(self) -> None:
        self.assertEqual(
            refresh_platform_metadata.extract_manbo_author("鹿从今夜白原著 中文广播剧《测试》"),
            "鹿从今夜白",
        )


class MissevanAuthorTests(unittest.TestCase):
    def test_existing_author_has_priority_over_api_and_abstract(self) -> None:
        for author in ("手写作者", "  手写作者  "):
            with self.subTest(author=author):
                with patch.object(refresh_platform_metadata, "extract_missevan_author") as extract:
                    node, _entries = refresh_platform_metadata.build_missevan_base_node(
                        {"drama": {"id": 96486, "author": "接口作者", "abstract": "秦三见原著"}},
                        4, existing_author=author,
                    )
                self.assertEqual(node["author"], author)
                extract.assert_not_called()

    def test_empty_existing_author_uses_api_then_abstract(self) -> None:
        for existing in (None, "", " \n "):
            for remote, expected in (("接口作者", "接口作者"), ("", "秦三见")):
                with self.subTest(existing=existing, remote=remote):
                    node, _entries = refresh_platform_metadata.build_missevan_base_node(
                        {"drama": {"id": 96486, "author": remote, "abstract": "秦三见原著"}},
                        4, existing_author=existing,
                    )
                    self.assertEqual(node["author"], expected)

    def test_force_refresh_preserves_stored_author(self) -> None:
        store = {"96486": {"dramaId": 96486, "title": "恋爱法则", "type": 3,
                           "author": "手写作者", "fallbackCvNames": ["主役未知"]}}
        payload = {"info": {"drama": {"id": 96486, "name": "恋爱法则", "catalog": 93,
                                      "author": "接口作者", "abstract": "秦三见原著"}}}
        with (
            patch.object(refresh_platform_metadata, "load_json", side_effect=[store, {}]),
            patch.object(refresh_platform_metadata, "MissevanRequester") as requester,
            patch.object(refresh_platform_metadata, "save_missevan_store"),
            patch.object(refresh_platform_metadata, "save_json"),
            patch("builtins.print"),
        ):
            requester.return_value.request_json.return_value = payload
            stats = refresh_platform_metadata.refresh_missevan(force=True, update_counts=False)
        self.assertEqual(stats["processed"], 1)
        self.assertEqual(store["96486"]["author"], "手写作者")

    def test_extracts_credits_from_html_abstract(self) -> None:
        examples = [
            ("<p>晋江文学城，<strong>淮上</strong>原著，广播剧。</p>", "淮上"),
            ("<p>长佩文学 清明谷雨原作</p>", "清明谷雨"),
            ("<p>秦三见原著，煜声工作室出品。</p>", "秦三见"),
            ("<p>晋江文学城&nbsp;淮上原著</p>", "淮上"),
            ("<p>故事中他正是原著中的反派。</p><p>秦三见原著。</p>", "秦三见"),
        ]
        for abstract, expected in examples:
            with self.subTest(abstract=abstract):
                self.assertEqual(refresh_platform_metadata.extract_missevan_author(abstract), expected)

    def test_base_node_prefers_platform_author_and_falls_back_only_when_empty(self) -> None:
        for author, expected in [("平台作者", "平台作者"), ("", "秦三见"),
                                 (None, "秦三见"), ("  ", "秦三见")]:
            with self.subTest(author=author):
                node, _entries = refresh_platform_metadata.build_missevan_base_node(
                    {"drama": {"id": 96486, "author": author,
                               "abstract": "<p>秦三见原著，煜声工作室出品。</p>"}}, 4,
                )
                self.assertEqual(node["author"], expected)

    def test_no_credit_keeps_author_empty(self) -> None:
        for abstract in [None, "", "<p>欢迎收听。</p>", "<p>这个人正是原著中的反派。</p>"]:
            with self.subTest(abstract=abstract):
                node, _entries = refresh_platform_metadata.build_missevan_base_node(
                    {"drama": {"id": 96486, "abstract": abstract}}, 4,
                )
                self.assertEqual(node["author"], "")


class ManboCvFallbackTests(unittest.TestCase):
    def test_memory_rift_manual_leads_survive_api_order_and_missing_actors(self) -> None:
        identities = [
            (1825104379909, "景向谁依", "景向谁依『scc7000』", "封亦"),
            (1867638054916, "顾辰", "顾辰№♪浮声绘梦", "席恙"),
        ]
        leads = [
            {"dramaRoleType": 2, "cvResp": {"id": cv_id, "nickname": nickname},
             "role": f"饰:{role}"}
            for cv_id, _name, nickname, role in identities
        ]
        supporting = [
            {"dramaRoleType": 2, "cvResp": {"id": 2064972075026, "nickname": "用户2064972075026"}, "role": "饰:夏衍"},
            {"dramaRoleType": 2, "cvResp": {"id": 2407198445576, "nickname": "艺海佳音_齐杰"}, "role": "饰:封老爷子"},
        ]
        for drama_id in ("1875551878436094023", "2098564984379277328"):
            for actors in (supporting + leads, list(reversed(leads)) + supporting,
                           supporting + leads[:1], supporting, []):
                with self.subTest(drama_id=drama_id, actors=actors):
                    payload = {"data": {
                        "title": "重生之记忆裂痕", "category": 1,
                        "categoryLabels": [{"name": "纯爱"}], "cvRespList": actors,
                        "desc": "主役：夏衍-用户2064972075026、封老爷子-齐杰",
                    }}
                    record = {"dramaId": drama_id, "mainCvIds": [2064972075026, 2407198445576]}
                    with patch.object(refresh_platform_metadata, "extract_manbo_intro_cv_candidates") as fallback:
                        for _ in range(2):
                            record = refresh_platform_metadata.build_manbo_record(
                                record, payload, {row[0]: row[1] for row in identities},
                            )
                            self.assertEqual(record["mainCvIds"], [row[0] for row in identities])
                            self.assertEqual(record["mainCvNames"], [row[1] for row in identities])
                            self.assertEqual(record["mainCvRoleNames"], [row[3] for row in identities])
                            self.assertEqual(len(record["mainCvNicknames"]), 2)
                        fallback.assert_not_called()

    def test_memory_rift_manual_leads_have_canonical_names_without_api_or_map(self) -> None:
        for drama_id in ("1875551878436094023", "2098564984379277328"):
            with self.subTest(drama_id=drama_id):
                record = refresh_platform_metadata.build_manbo_record(
                    {"dramaId": drama_id}, {"data": {"category": 1}}, {},
                )
                self.assertEqual(record["mainCvIds"], [1825104379909, 1867638054916])
                self.assertEqual(record["mainCvNames"], ["景向谁依", "顾辰"])
                self.assertEqual(record["mainCvRoleNames"], ["封亦", "席恙"])

    def test_fixed_audio_dramas_keep_unknown_cvs_across_repeated_refreshes(self) -> None:
        payload = {"data": {
            "title": "平台改名后的作品", "category": 1,
            "radioDramaCategoryResp": {"name": "广播剧"},
            "cvRespList": [{"dramaRoleType": 2, "platUid": 1001,
                            "cvResp": {"id": 1001, "nickname": "平台主役"}, "role": "饰:角色"}],
        }}
        for drama_id in ("2241266599933771973",):
            with self.subTest(drama_id=drama_id):
                record = {"dramaId": drama_id}
                for _ in range(2):
                    record = refresh_platform_metadata.build_manbo_record(record, payload)
                    self.assertEqual((record["catalog"], record["catalogName"]), (5, "有声剧"))
                    self.assertEqual(record["mainCvIds"], [])
                    self.assertEqual(record["mainCvRoleNames"], [])
                    self.assertEqual(platform_sync.manbo_main_cv_display_names(record), ["暂无"])
                    self.assertEqual(record["mainCvSource"], "manual")
                    self.assertFalse(record["mainCvReviewRequired"])

    def test_hongloumeng_preserves_three_canonical_cvs_across_repeated_refreshes(self) -> None:
        identities = [
            (7783, 2344848470068, "刘蕊", "刘蕊R-L", "林黛玉"),
            (1111, 1920970620966, "斑马", "配音演员斑马", "贾宝玉"),
            (3954, 3129033830432, "刘颐诺", "颐诺是溜溜晴儿", "薛宝钗"),
        ]
        combined_map = {
            name: {"missevanCvId": cat_id, "manboCvId": manbo_id,
                   "displayName": name, "aliases": [nickname]}
            for cat_id, manbo_id, name, nickname, _role in identities
        }
        payload = {"data": {
            "title": "红楼梦有声剧", "category": 1,
            "categoryLabels": [{"name": "全年龄"}],
            "cvRespList": [
                {"dramaRoleType": 2, "cvNickname": nickname,
                 "cvResp": {"id": manbo_id, "nickname": nickname}, "role": f"饰:{role}"}
                for _cat_id, manbo_id, _name, nickname, role in identities
            ],
        }}
        record = {"dramaId": "2274226385121706088"}
        payload["data"]["cvPerformMainRespList"] = deepcopy(payload["data"]["cvRespList"])
        with patch.object(refresh_platform_metadata, "load_combined_map", return_value=combined_map):
            name_map = refresh_platform_metadata.build_manbo_cv_name_map()
        for _ in range(2):
            record = refresh_platform_metadata.build_manbo_record(record, payload, name_map)
            refresh_platform_metadata.finalize_manbo_records([record])
            self.assertEqual((record["catalog"], record["catalogName"]), (5, "有声剧"))
            self.assertEqual(record["mainCvIds"], [row[1] for row in identities])
            self.assertEqual(record["mainCvNames"], [row[2] for row in identities])
            self.assertEqual(record["mainCvNicknames"], [row[3] for row in identities])
            self.assertEqual(record["mainCvRoleNames"], [row[4] for row in identities])

    def test_fixed_audio_drama_overrides_apply_even_when_refresh_is_skipped(self) -> None:
        drama_id = "2241266599933771973"
        record = {"dramaId": drama_id, "name": "三国演义有声剧", "catalog": 1,
                  "catalogName": "广播剧", "createTime": "2026.07", "mainCvIds": [1001],
                  "mainCvNames": ["平台主役"], "author": "罗贯中", "needpay": True, "vipFree": 1}
        with (
            patch.object(refresh_platform_metadata, "load_json", return_value={"records": [record]}),
            patch.object(refresh_platform_metadata, "load_cache", return_value={
                "counts": {drama_id: {"view_count": 123}}, "_meta": {},
            }),
            patch.object(refresh_platform_metadata, "build_manbo_cv_name_map", return_value={}),
            patch.object(refresh_platform_metadata, "request_manbo_json") as request,
            patch.object(refresh_platform_metadata, "save_json"),
            patch.object(refresh_platform_metadata, "save_cache"),
        ):
            stats = refresh_platform_metadata.refresh_manbo(force=False)

        self.assertEqual(stats["skipped"], 1)
        request.assert_not_called()
        self.assertEqual((record["catalog"], record["catalogName"]), (5, "有声剧"))
        self.assertEqual(record["mainCvIds"], [])
        self.assertEqual(platform_sync.manbo_main_cv_display_names(record), ["暂无"])

    def test_manual_unknown_cv_marker_overrides_platform_cvs(self) -> None:
        record = refresh_platform_metadata.build_manbo_record(
            {
                "dramaId": "200",
                "mainCvNames": ["主役未知"],
                "mainCvNicknames": ["主役未知"],
            },
            {
                "data": {
                    "title": "测试剧",
                    "category": 1,
                    "categoryLabels": [],
                    "cvRespList": [
                        {
                            "dramaRoleType": 2,
                            "platUid": 1001,
                            "cvResp": {"id": 1001, "nickname": "真实主役"},
                            "role": "饰:角色",
                        }
                    ],
                    "setRespList": [],
                }
            },
        )

        self.assertEqual(record["mainCvIds"], [])
        self.assertEqual(record["mainCvNames"], ["主役未知"])
        self.assertEqual(platform_sync.manbo_main_cv_display_names(record), ["暂无"])

    def test_upsert_manbo_rejects_non_numeric_id_before_loading_store(self) -> None:
        with patch.object(refresh_platform_metadata, "load_json") as load_store:
            with self.assertRaisesRegex(ValueError, "ASCII digits required"):
                refresh_platform_metadata.upsert_manbo_drama_ids(["drama-1"])

        load_store.assert_not_called()

    def test_build_manbo_record_falls_back_to_nickname_when_map_missing(self) -> None:
        payload = {
                "data": {
                    "title": "测试剧",
                    "coverPic": "https://cover.test/manbo.jpg",
                    "category": 1,
                    "categoryLabels": [{"name": "纯爱"}],
                "cvRespList": [
                    {
                        "dramaRoleType": 2,
                        "platUid": 1001,
                        "cvResp": {"id": 1001, "nickname": "映射昵称"},
                        "cvNickname": "接口昵称甲",
                        "role": "饰:甲",
                    },
                    {
                        "dramaRoleType": 2,
                        "platUid": 1002,
                        "cvResp": {"id": 1002, "nickname": "接口昵称乙"},
                        "cvNickname": "接口昵称乙",
                        "role": "饰:乙",
                    },
                ],
                "setRespList": [],
            }
        }

        record = refresh_platform_metadata.build_manbo_record(
            {"dramaId": "drama-1"},
            payload,
            {1001: "规范名甲"},
        )

        self.assertEqual(record["mainCvNames"], ["规范名甲", "接口昵称乙"])
        self.assertEqual(record["cover"], "https://cover.test/manbo.jpg")

    def test_build_manbo_record_preserves_existing_cover_when_api_cover_is_empty(self) -> None:
        record = refresh_platform_metadata.build_manbo_record(
            {"dramaId": "2235647356781461610", "cover": "https://cover.test/existing.jpg"},
            {"data": {"title": "测试剧", "cover": "", "category": 1, "categoryLabels": [], "setRespList": []}},
        )

        self.assertEqual(record["cover"], "https://cover.test/existing.jpg")

    def test_build_manbo_record_uses_first_available_manbo_cover_field(self) -> None:
        record = refresh_platform_metadata.build_manbo_record(
            {"dramaId": "2235627191910006844", "cover": ""},
            {
                "data": {
                    "title": "学不乖",
                    "coverPic": "",
                    "largePic": "https://cover.test/large.jpg",
                    "cover": "https://cover.test/cover.jpg",
                    "category": 1,
                    "categoryLabels": [],
                    "setRespList": [],
                }
            },
        )

        self.assertEqual(record["cover"], "https://cover.test/large.jpg")


class MissevanCoverTests(unittest.TestCase):
    def test_build_missevan_base_node_keeps_cover(self) -> None:
        node, _entries = refresh_platform_metadata.build_missevan_base_node(
            {
                "drama": {
                    "id": 93605,
                    "name": "猫耳测试剧",
                    "cover": "https://cover.test/missevan.jpg",
                    "catalog": 89,
                    "pay_type": 1,
                    "price": 1,
                },
                "cvs": [],
                "episodes": {"episode": []},
            },
            4,
        )

        self.assertEqual(node["cover"], "https://cover.test/missevan.jpg")

    def test_record_override_applies_before_complete_record_is_skipped(self) -> None:
        store = {
            "95512": {
                "title": "守望青绿",
                "dramaId": 95512,
                "maincvs": [],
                "cvroles": {},
                "cvnames": {},
                "fallbackCvNames": ["暂无"],
                "fallbackCvRoles": {},
                "type": 3,
                "catalog": 89,
                "cover": "https://cover.test/95512.jpg",
                "createTime": "2026.08",
                "author": "旧作者",
                "needpay": False,
                "is_member": False,
            }
        }

        with (
            patch.object(refresh_platform_metadata, "load_json", side_effect=[store, {}]),
            patch.object(refresh_platform_metadata, "save_missevan_store") as save_store,
            patch.object(refresh_platform_metadata, "save_json"),
            patch.object(refresh_platform_metadata, "MissevanRequester") as requester_type,
        ):
            stats = refresh_platform_metadata.refresh_missevan(
                force=False,
                update_counts=False,
            )

        self.assertEqual(stats["skipped"], 1)
        requester_type.return_value.request_json.assert_not_called()
        saved_store = save_store.call_args.args[1]
        self.assertEqual(saved_store["95512"]["author"], "中共重庆市委宣传部")
        self.assertEqual(saved_store["95512"]["fallbackCvNames"], ["主役未知"])

    def test_manual_maincv_override_applies_without_api_cvs(self) -> None:
        node, _entries = refresh_platform_metadata.build_missevan_base_node(
            {
                "drama": {
                    "id": 95220,
                    "name": "穿到包养文里搞事业 . 全一季",
                    "cover": "https://cover.test/95220.jpg",
                    "catalog": 93,
                },
                "cvs": [],
                "episodes": {"episode": []},
            },
            4,
        )

        self.assertEqual(node["maincvs"], [1159, 1070])
        self.assertEqual(node["cvnames"], {"1159": "X杰", "1070": "八千里路"})
        self.assertEqual(node["cvroles"], {"1159": "岑越", "1070": "时鄞"})

    def test_manual_name_only_override_replaces_platform_maincvs(self) -> None:
        node = refresh_platform_metadata.apply_missevan_record_field_overrides(
            {
                "author": "",
                "maincvs": [123],
                "cvnames": {"123": "错误主役"},
                "cvroles": {"123": "错误角色"},
            },
            "95512",
        )

        self.assertEqual(node["author"], "中共重庆市委宣传部")
        self.assertEqual(node["maincvs"], [])
        self.assertEqual(node["cvnames"], {})
        self.assertEqual(node["cvroles"], {})
        self.assertEqual(node["fallbackCvNames"], ["主役未知"])
        self.assertEqual(node["fallbackCvRoles"], {})
        entries = platform_sync.missevan_main_cv_entries(node)
        self.assertEqual(entries[0]["display_name"], "暂无")
        self.assertTrue(entries[0]["unknown"])


class MissevanCvMapEntryTests(unittest.TestCase):
    def test_symbol_only_intro_candidates_never_search_or_allocate_cv_ids(self) -> None:
        candidates = [
            {"role_name": "« ✦", "display_name": "⋆—————⋆— ✦ »"},
            {"role_name": "郁飞尘", "display_name": "⋆✦"},
            {"role_name": "⋆✦", "display_name": "苏尚卿"},
        ]
        combined_map = {}
        search = Mock(return_value=None)
        allocator = Mock(return_value="ffa2483f-ee29-4349-a2ef-87c7a21a3140")
        with patch.object(refresh_platform_metadata, "save_combined_map") as save_map:
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {"type": 4, "maincvs": []}, "97523", candidates,
                combined_map=combined_map, search_cv=search,
                generated_cv_id_allocator=allocator,
            )

        search.assert_not_called()
        allocator.assert_not_called()
        save_map.assert_not_called()
        self.assertEqual(combined_map, {})
        self.assertEqual(updated["maincvs"], [])
        self.assertNotIn("fallbackCvNames", updated)

    def test_upsert_missevan_cv_map_entry_initializes_avatar(self) -> None:
        combined_map = {}

        refresh_platform_metadata.upsert_missevan_cv_map_entry(combined_map, "CV A", 11)

        self.assertIn("avatar", combined_map["CV A"])
        self.assertEqual(combined_map["CV A"]["avatar"], "")

    def test_intro_search_miss_creates_name_only_cv_entry(self) -> None:
        combined_map = {}
        with patch.object(refresh_platform_metadata, "save_combined_map") as save_map:
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {"maincvs": []},
                "94602",
                [{"role_name": "季南溪", "display_name": "林风"}],
                combined_map=combined_map,
                search_cv=Mock(return_value=None),
            )

        self.assertEqual(updated["fallbackCvNames"], ["林风"])
        self.assertEqual(updated["fallbackCvRoles"], {"林风": "季南溪"})
        self.assertIsNone(combined_map["林风"]["missevanCvId"])
        self.assertEqual(combined_map["林风"]["notes"], "猫耳搜索未命中，以显示名称识别")
        save_map.assert_called_once_with(combined_map)

    def test_intro_search_miss_uses_generated_numeric_id_when_allocator_is_available(self) -> None:
        combined_map = {}
        allocator = Mock(return_value=331234)
        with patch.object(refresh_platform_metadata, "save_combined_map"):
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {"type": 4, "maincvs": []},
                "94602",
                [{"role_name": "季南溪", "display_name": "林风"}],
                combined_map=combined_map,
                search_cv=Mock(return_value=None),
                generated_cv_id_allocator=allocator,
            )

        self.assertEqual(updated["maincvs"], [331234])
        self.assertEqual(updated["cvnames"], {"331234": "林风"})
        self.assertEqual(updated["cvroles"], {"331234": "季南溪"})
        self.assertNotIn("fallbackCvNames", updated)
        self.assertEqual(combined_map["林风"]["missevanCvId"], 331234)

    def test_generated_id_upgrades_when_search_finds_real_id(self) -> None:
        combined_map = {
            "林风": {
                "cvId": 331234,
                "missevanCvId": 331234,
                "displayName": "林风",
                "aliases": [],
            }
        }
        replacements: dict[int, int] = {}
        with patch.object(refresh_platform_metadata, "save_combined_map"):
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {
                    "type": 4,
                    "maincvs": [331234],
                    "cvnames": {"331234": "林风"},
                    "cvroles": {"331234": "季南溪"},
                },
                "94602",
                [{"role_name": "季南溪", "display_name": "林风"}],
                combined_map=combined_map,
                search_cv=Mock(return_value={"cv_id": 1234, "display_name": "林风"}),
                generated_cv_id_allocator=Mock(),
                generated_id_replacements=replacements,
            )

        self.assertEqual(updated["maincvs"], [1234])
        self.assertEqual(combined_map["林风"]["missevanCvId"], 1234)
        self.assertEqual(replacements, {331234: 1234})

    def test_generated_id_upgrade_updates_original_key_when_search_name_changes(self) -> None:
        combined_map = {
            "旧账号名": {
                "cvId": 331234,
                "missevanCvId": 331234,
                "displayName": "旧账号名",
                "aliases": [],
            }
        }
        replacements: dict[int, int] = {}
        with patch.object(refresh_platform_metadata, "save_combined_map"):
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {
                    "type": 4,
                    "maincvs": [331234],
                    "cvnames": {"331234": "旧账号名"},
                    "cvroles": {"331234": "角色"},
                },
                "drama-1",
                [{"role_name": "角色", "display_name": "旧账号名", "account_name": "正式名"}],
                combined_map=combined_map,
                search_cv=Mock(
                    side_effect=lambda name: (
                        {"cv_id": 1234, "display_name": "正式名"} if name == "正式名" else None
                    )
                ),
                generated_id_replacements=replacements,
            )

        self.assertEqual(set(combined_map), {"旧账号名"})
        self.assertEqual(combined_map["旧账号名"]["missevanCvId"], 1234)
        self.assertEqual(combined_map["旧账号名"]["displayName"], "正式名")
        self.assertIn("旧账号名", combined_map["旧账号名"]["aliases"])
        self.assertEqual(updated["maincvs"], [1234])
        self.assertEqual(replacements, {331234: 1234})

    def test_generated_id_upgrade_merges_into_existing_real_id_record(self) -> None:
        combined_map = {
            "旧账号名": {
                "cvId": 331234,
                "missevanCvId": 331234,
                "displayName": "旧账号名",
                "aliases": ["旧别名"],
                "avatar": "old-avatar",
            },
            "正式名": {
                "cvId": 1234,
                "missevanCvId": 1234,
                "displayName": "正式名",
                "aliases": [],
                "avatar": "",
                "notes": "人工确认记录",
            },
        }
        replacements: dict[int, int] = {}
        with patch.object(refresh_platform_metadata, "save_combined_map"):
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {
                    "type": 4,
                    "maincvs": [331234],
                    "cvnames": {"331234": "旧账号名"},
                    "cvroles": {"331234": "角色"},
                },
                "drama-1",
                [{"role_name": "角色", "display_name": "旧账号名", "account_name": "正式名"}],
                combined_map=combined_map,
                search_cv=Mock(
                    side_effect=lambda name: (
                        {"cv_id": 1234, "display_name": "正式名"} if name == "正式名" else None
                    )
                ),
                generated_id_replacements=replacements,
            )

        self.assertEqual(set(combined_map), {"正式名"})
        self.assertEqual(combined_map["正式名"]["missevanCvId"], 1234)
        self.assertEqual(combined_map["正式名"]["avatar"], "old-avatar")
        self.assertIn("旧账号名", combined_map["正式名"]["aliases"])
        self.assertIn("旧别名", combined_map["正式名"]["aliases"])
        self.assertIn("人工确认记录", combined_map["正式名"]["notes"])
        self.assertIn("自动生成 CVID 331234", combined_map["正式名"]["notes"])
        self.assertEqual(updated["maincvs"], [1234])
        self.assertEqual(replacements, {331234: 1234})

    def test_account_name_merges_existing_name_only_record_into_real_record(self) -> None:
        combined_map = {
            "署名": {
                "cvId": None,
                "missevanCvId": None,
                "displayName": "署名",
                "aliases": [],
            },
            "账号": {
                "cvId": 123,
                "missevanCvId": 123,
                "displayName": "账号",
                "aliases": [],
                "notes": "人工确认记录",
            },
        }

        with patch.object(refresh_platform_metadata, "save_combined_map"):
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {"type": 4, "maincvs": [], "cvnames": {}, "cvroles": {}},
                "drama-1",
                [{"role_name": "角色", "display_name": "署名", "account_name": "账号"}],
                combined_map=combined_map,
                search_cv=None,
            )

        self.assertEqual(set(combined_map), {"账号"})
        self.assertIn("署名", combined_map["账号"]["aliases"])
        self.assertEqual(combined_map["账号"]["notes"], "人工确认记录")
        self.assertEqual(updated["maincvs"], [123])

    def test_account_name_preserves_conflicting_manbo_mappings(self) -> None:
        combined_map = {
            "署名": {
                "cvId": None,
                "missevanCvId": None,
                "manboCvId": 111,
                "displayName": "署名",
                "aliases": [],
            },
            "账号": {
                "cvId": 123,
                "missevanCvId": 123,
                "manboCvId": 222,
                "displayName": "账号",
                "aliases": [],
            },
        }
        ambiguities: list[str] = []

        with patch.object(refresh_platform_metadata, "save_combined_map") as save_map:
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {"type": 4, "maincvs": [], "cvnames": {}, "cvroles": {}},
                "drama-1",
                [{"role_name": "角色", "display_name": "署名", "account_name": "账号"}],
                combined_map=combined_map,
                search_cv=None,
                cv_upgrade_ambiguities=ambiguities,
            )

        self.assertEqual(set(combined_map), {"署名", "账号"})
        self.assertEqual(combined_map["署名"]["manboCvId"], 111)
        self.assertEqual(combined_map["账号"]["manboCvId"], 222)
        self.assertEqual(updated["fallbackCvNames"], ["署名"])
        self.assertEqual(len(ambiguities), 1)
        save_map.assert_not_called()

    def test_account_name_conflict_is_preserved_without_map_updates(self) -> None:
        combined_map = {
            "署名": {
                "cvId": None,
                "missevanCvId": None,
                "manboCvId": 111,
                "displayName": "署名",
                "aliases": [],
            },
            "账号": {
                "cvId": 123,
                "missevanCvId": 123,
                "manboCvId": 222,
                "displayName": "账号",
                "aliases": [],
            },
        }
        ambiguities: list[str] = []

        updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
            {"type": 4, "maincvs": [], "cvnames": {}, "cvroles": {}},
            "drama-1",
            [{"role_name": "角色", "display_name": "署名", "account_name": "账号"}],
            combined_map=combined_map,
            search_cv=None,
            update_combined_map=False,
            cv_upgrade_ambiguities=ambiguities,
        )

        self.assertEqual(set(combined_map), {"署名", "账号"})
        self.assertEqual(updated["fallbackCvNames"], ["署名"])
        self.assertEqual(len(ambiguities), 1)

    def test_account_resolution_removes_existing_fallback_alias(self) -> None:
        combined_map = {
            "署名": {
                "cvId": None,
                "missevanCvId": None,
                "displayName": "署名",
                "aliases": [],
            },
            "账号": {
                "cvId": 123,
                "missevanCvId": 123,
                "displayName": "账号",
                "aliases": [],
            },
        }
        node = {
            "type": 4,
            "maincvs": [],
            "cvnames": {},
            "cvroles": {},
            "fallbackCvNames": ["署名"],
            "fallbackCvRoles": {"署名": "角色"},
        }

        with patch.object(refresh_platform_metadata, "save_combined_map"):
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                node,
                "drama-1",
                [{"role_name": "角色", "display_name": "署名", "account_name": "账号"}],
                combined_map=combined_map,
                search_cv=None,
                existing_entries_first=True,
            )

        self.assertEqual(updated["maincvs"], [123])
        self.assertNotIn("fallbackCvNames", updated)
        self.assertNotIn("fallbackCvRoles", updated)
        self.assertEqual(len(refresh_platform_metadata.missevan_main_cv_entries(updated)), 1)

    def test_account_name_merges_generated_display_record_into_real_record(self) -> None:
        combined_map = {
            "心念": {
                "cvId": 337329,
                "missevanCvId": 337329,
                "manboCvId": None,
                "displayName": "心念",
                "aliases": [],
                "avatar": "",
            },
            "心念多个心": {
                "cvId": 3853,
                "missevanCvId": 3853,
                "manboCvId": 2948274737182,
                "displayName": "心念多个心",
                "aliases": [],
                "avatar": "real-avatar",
            },
        }
        replacements: dict[int, int] = {}
        search = Mock()

        with patch.object(refresh_platform_metadata, "save_combined_map"):
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {
                    "type": 4,
                    "maincvs": [337329, 3363],
                    "cvnames": {"337329": "心念", "3363": "刘一鸣"},
                    "cvroles": {"337329": "江也", "3363": "陆远之"},
                },
                "94915",
                [{"role_name": "江也", "display_name": "心念", "account_name": "心念多个心"}],
                combined_map=combined_map,
                search_cv=search,
                generated_id_replacements=replacements,
                existing_entries_first=True,
            )

        self.assertEqual(set(combined_map), {"心念多个心"})
        self.assertEqual(combined_map["心念多个心"]["missevanCvId"], 3853)
        self.assertEqual(combined_map["心念多个心"]["manboCvId"], 2948274737182)
        self.assertEqual(combined_map["心念多个心"]["avatar"], "real-avatar")
        self.assertIn("心念", combined_map["心念多个心"]["aliases"])
        self.assertEqual(updated["maincvs"], [3853, 3363])
        self.assertEqual(replacements, {337329: 3853})
        search.assert_not_called()

    def test_account_resolution_migrates_stale_generated_drama_after_map_was_merged(self) -> None:
        combined_map = {
            "心念多个心": {
                "cvId": 3853,
                "missevanCvId": 3853,
                "manboCvId": 2948274737182,
                "displayName": "心念多个心",
                "aliases": ["心念"],
                "avatar": "real-avatar",
            },
        }
        replacements: dict[int, int] = {}

        with patch.object(refresh_platform_metadata, "save_combined_map"):
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {
                    "type": 4,
                    "maincvs": [337329, 3363],
                    "cvnames": {"337329": "心念", "3363": "刘一鸣"},
                    "cvroles": {"337329": "江也", "3363": "陆远之"},
                },
                "94915",
                [{"role_name": "江也", "display_name": "心念", "account_name": "心念多个心"}],
                combined_map=combined_map,
                search_cv=Mock(),
                generated_id_replacements=replacements,
                existing_entries_first=True,
            )

        self.assertEqual(updated["maincvs"], [3853, 3363])
        self.assertEqual(replacements, {337329: 3853})

    def test_existing_generated_entry_does_not_suppress_ambiguous_display_map(self) -> None:
        combined_map = {
            "署名甲": {
                "cvId": 100,
                "missevanCvId": 100,
                "displayName": "署名甲",
                "aliases": ["署名"],
            },
            "署名乙": {
                "cvId": 200,
                "missevanCvId": 200,
                "displayName": "署名乙",
                "aliases": ["署名", "账号"],
            },
        }
        ambiguities: list[str] = []

        updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
            {
                "type": 4,
                "maincvs": [337329],
                "cvnames": {"337329": "署名"},
                "cvroles": {"337329": "角色"},
            },
            "drama-1",
            [{"role_name": "角色", "display_name": "署名", "account_name": "账号"}],
            combined_map=combined_map,
            search_cv=Mock(),
            update_combined_map=False,
            cv_upgrade_ambiguities=ambiguities,
            existing_entries_first=True,
        )

        self.assertEqual(updated["maincvs"], [337329])
        self.assertEqual(len(ambiguities), 1)
        self.assertIn("display name map has multiple targets", ambiguities[0])

    def test_existing_real_display_match_is_not_overridden_by_account(self) -> None:
        combined_map = {
            "刘一鸣": {
                "cvId": 3363,
                "missevanCvId": 3363,
                "displayName": "刘一鸣",
                "aliases": [],
            },
            "无关账号": {
                "cvId": 999,
                "missevanCvId": 999,
                "displayName": "无关账号",
                "aliases": [],
            },
        }
        search = Mock()

        updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
            {"type": 4, "maincvs": [], "cvnames": {}, "cvroles": {}},
            "drama-1",
            [{"role_name": "角色", "display_name": "刘一鸣", "account_name": "无关账号"}],
            combined_map=combined_map,
            search_cv=search,
            update_combined_map=False,
        )

        self.assertEqual(updated["maincvs"], [3363])
        search.assert_not_called()

    def test_conflicting_display_and_account_search_results_fail_closed(self) -> None:
        search = Mock(
            side_effect=lambda name: {
                "cv_id": 100 if name == "署名" else 200,
                "display_name": name,
            }
        )
        allocator = Mock()
        ambiguities: list[str] = []

        with patch.object(refresh_platform_metadata, "save_combined_map") as save_map:
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {"type": 4, "maincvs": [], "cvnames": {}, "cvroles": {}},
                "drama-1",
                [{"role_name": "角色", "display_name": "署名", "account_name": "账号"}],
                combined_map={},
                search_cv=search,
                generated_cv_id_allocator=allocator,
                cv_upgrade_ambiguities=ambiguities,
            )

        self.assertEqual(updated["fallbackCvNames"], ["署名"])
        self.assertEqual(len(ambiguities), 1)
        allocator.assert_not_called()
        save_map.assert_not_called()

    def test_ambiguous_display_map_is_not_bypassed_by_account_match(self) -> None:
        combined_map = {
            "署名甲": {
                "cvId": 100,
                "missevanCvId": 100,
                "displayName": "署名甲",
                "aliases": ["署名"],
            },
            "署名乙": {
                "cvId": 200,
                "missevanCvId": 200,
                "displayName": "署名乙",
                "aliases": ["署名", "账号"],
            },
        }
        ambiguities: list[str] = []

        updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
            {"type": 4, "maincvs": [], "cvnames": {}, "cvroles": {}},
            "drama-1",
            [{"role_name": "角色", "display_name": "署名", "account_name": "账号"}],
            combined_map=combined_map,
            search_cv=Mock(),
            update_combined_map=False,
            cv_upgrade_ambiguities=ambiguities,
        )

        self.assertEqual(updated["fallbackCvNames"], ["署名"])
        self.assertEqual(len(ambiguities), 1)
        self.assertIn("display name map has multiple targets", ambiguities[0])

    def test_non_exact_injected_search_result_is_rejected(self) -> None:
        allocator = Mock()

        updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
            {"type": 4, "maincvs": [], "cvnames": {}, "cvroles": {}},
            "drama-1",
            [{"role_name": "角色", "display_name": "心念"}],
            combined_map={},
            search_cv=Mock(return_value={"cv_id": 3853, "display_name": "心念多个心"}),
            update_combined_map=False,
            generated_cv_id_allocator=allocator,
        )

        self.assertEqual(updated["fallbackCvNames"], ["心念"])
        allocator.assert_not_called()

    def test_generated_id_upgrade_with_multiple_real_targets_is_reported_and_preserved(self) -> None:
        combined_map = {
            "旧账号名": {"cvId": 331234, "missevanCvId": 331234, "displayName": "旧账号名", "aliases": []},
            "正式名甲": {"cvId": 1234, "missevanCvId": 1234, "displayName": "正式名甲", "aliases": []},
            "正式名乙": {"cvId": 1234, "missevanCvId": 1234, "displayName": "正式名乙", "aliases": []},
        }
        original_map = {key: dict(value) for key, value in combined_map.items()}
        replacements: dict[int, int] = {}
        ambiguities: list[str] = []
        with patch.object(refresh_platform_metadata, "save_combined_map") as save_map:
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {
                    "type": 4,
                    "maincvs": [331234],
                    "cvnames": {"331234": "旧账号名"},
                    "cvroles": {"331234": "角色"},
                },
                "drama-1",
                [{"role_name": "角色", "display_name": "旧账号名", "account_name": "正式名"}],
                combined_map=combined_map,
                search_cv=Mock(
                    side_effect=lambda name: (
                        {"cv_id": 1234, "display_name": "正式名"} if name == "正式名" else None
                    )
                ),
                generated_id_replacements=replacements,
                cv_upgrade_ambiguities=ambiguities,
            )

        self.assertEqual(combined_map, original_map)
        self.assertEqual(updated["maincvs"], [331234])
        self.assertEqual(replacements, {})
        self.assertEqual(len(ambiguities), 1)
        self.assertIn("targets=正式名乙,正式名甲", ambiguities[0])
        save_map.assert_not_called()

    def test_existing_generated_id_is_reused_when_search_still_misses(self) -> None:
        combined_map = {
            "林风": {
                "cvId": 331234,
                "missevanCvId": 331234,
                "displayName": "林风",
                "aliases": [],
            }
        }
        allocator = Mock()
        updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
            {"type": 4, "maincvs": []},
            "94602",
            [{"role_name": "季南溪", "display_name": "林风"}],
            combined_map=combined_map,
            search_cv=Mock(return_value=None),
            update_combined_map=False,
            generated_cv_id_allocator=allocator,
        )

        self.assertEqual(updated["maincvs"], [331234])
        allocator.assert_not_called()

    def test_intro_fallback_merges_numeric_and_name_only_main_cv(self) -> None:
        combined_map = {}
        with patch.object(refresh_platform_metadata, "save_combined_map"):
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {
                    "type": 4,
                    "maincvs": [11],
                    "cvnames": {"11": "已知CV"},
                    "cvroles": {"11": "角色甲"},
                },
                "drama-1",
                [
                    {"role_name": "角色甲", "display_name": "已知CV"},
                    {"role_name": "角色乙", "display_name": "未知CV"},
                ],
                combined_map=combined_map,
                search_cv=Mock(return_value=None),
            )

        self.assertEqual(updated["maincvs"], [11])
        self.assertEqual(updated["cvroles"], {"11": "角色甲"})
        self.assertEqual(updated["fallbackCvNames"], ["未知CV"])
        self.assertEqual(updated["fallbackCvRoles"], {"未知CV": "角色乙"})
        self.assertNotIn("已知CV", combined_map)
        self.assertIn("未知CV", combined_map)

    def test_intro_fallback_keeps_numeric_cv_when_multiple_names_are_unresolved(self) -> None:
        combined_map = {}
        with patch.object(refresh_platform_metadata, "save_combined_map"):
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {
                    "type": 4,
                    "maincvs": [11],
                    "cvnames": {"11": "已知CV"},
                    "cvroles": {"11": "角色甲"},
                },
                "drama-1",
                [
                    {"role_name": "角色乙", "display_name": "未知CV乙"},
                    {"role_name": "角色丙", "display_name": "未知CV丙"},
                ],
                combined_map=combined_map,
                search_cv=Mock(return_value=None),
            )

        self.assertEqual(updated["maincvs"], [11])
        self.assertEqual(updated["fallbackCvNames"], ["未知CV乙"])
        self.assertNotIn("未知CV丙", updated["fallbackCvRoles"])


class MissevanIntroCvCandidateTests(unittest.TestCase):
    def test_97523_decorative_separator_does_not_displace_second_main_cv(self) -> None:
        intro = (
            "<p>❁配音组❁</p><p>配音导演：夏初临@夏初Lin-</p>"
            "<p>配音团队：729声工场@729声工场</p><p>录音师：阿凝、苗苗</p>"
            "<p>« ✦ —⋆—————⋆— ✦ »</p>"
            "<p>郁飞尘：张福正@小张福正了</p>"
            "<p>安菲尔：苏尚卿@西呱双</p><p>⋆✦</p><p>白　松：兰陶倚@兰陶倚729</p>"
        )
        rows = [{"sound_id": 13936865, "title": "方尖碑 第二季 · 定档预告", "intro": intro}]
        self.assertEqual(
            refresh_platform_metadata.collect_missevan_episode_intro_candidates(rows, method="preview"),
            [{"role_name": "郁飞尘", "display_name": "张福正", "account_name": "小张福正了"},
             {"role_name": "安菲尔", "display_name": "苏尚卿", "account_name": "西呱双"}],
        )

    def test_skips_symbol_only_fields_but_keeps_decorated_unicode_names(self) -> None:
        intro = (
            "<p>CAST</p><p>✦：苏尚卿</p><p>郁飞尘：⋆✦</p>"
            "<p>« ✦ —⋆—————⋆— ✦ »</p>"
            "<p>角色Ａ：✦声优Ｂ✦</p><p>役２：𝑪𝑽２</p><p>役３：山田・太郎</p>"
        )
        self.assertEqual(
            refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro, limit=100),
            [{"role_name": "角色Ａ", "display_name": "✦声优Ｂ✦"},
             {"role_name": "役２", "display_name": "𝑪𝑽２"},
             {"role_name": "役３", "display_name": "山田・太郎"}],
        )

    def test_extracts_social_account_and_truncates_following_text(self) -> None:
        self.assertEqual(
            refresh_platform_metadata.extract_missevan_intro_cv_identity("心念@心念多个心 其他内容"),
            ("心念", "心念多个心"),
        )

    def test_search_requires_one_exact_normalized_name(self) -> None:
        requester = Mock()
        requester.request_json.return_value = {
            "info": {
                "Datas": [
                    {"id": 3853, "name": "心念多个心"},
                    {"id": 1417, "name": "彭尧"},
                    {"id": 2975, "name": "家康"},
                ]
            }
        }

        self.assertIsNone(refresh_platform_metadata.search_missevan_cv("心念", requester))

    def test_search_accepts_exact_name_among_other_results(self) -> None:
        requester = Mock()
        requester.request_json.return_value = {
            "info": {
                "Datas": [
                    {"id": 3853, "name": "心念多个心"},
                    {"id": 1417, "name": "彭尧"},
                ]
            }
        }

        self.assertEqual(
            refresh_platform_metadata.search_missevan_cv("心念多个心", requester),
            {"cv_id": 3853, "display_name": "心念多个心"},
        )

    def test_97236_music_statement_is_not_a_main_cv(self) -> None:
        for heading in ("声明", "版权声明", "音乐声明"):
            with self.subTest(heading=heading):
                intro = ("<p>配音组</p><p>西法尔：犬十三</p><p>梅尼耶：妖翎</p>"
                         f"<p>{heading}：本剧中所出现的音乐</p><p>艾琳：函嘉澍_</p>")
                self.assertEqual(
                    refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro, limit=4),
                    [{"role_name": "西法尔", "display_name": "犬十三"},
                     {"role_name": "梅尼耶", "display_name": "妖翎"},
                     {"role_name": "艾琳", "display_name": "函嘉澍_"}],
                )

    def test_filters_all_production_role_keywords_and_compounds(self) -> None:
        roles = [
            "配音团队", "配音导演", "声音导演", "导演", "录音", "录音棚", "录音师", "录制",
            "监制", "剧本", "后期", "策划", "企划", "编剧", "制作人", "统筹", "对轨", "画本",
            "配乐", "原创配乐", "作词", "作曲", "演唱", "编曲", "和声", "混音", "母带",
            "rap", "RAP", "Rap", "海报设计", "视觉设计", "美工", "题字", "商务", "商务宣传",
            "字幕", "宣传", "宣发", "出品", "发行", "后期监制", "剧本监修", "原创配乐/混音",
        ]
        intro = "<p>配音组</p>" + "".join(f"<p>{role}：制作人员</p>" for role in roles) + "<p>角色甲：导演小王</p>"

        candidates = refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro, limit=100)

        self.assertEqual(candidates, [{"role_name": "角色甲", "display_name": "导演小王"}])

    def test_94916_skips_voice_team_before_selecting_main_cvs(self) -> None:
        intro = """
        <p>🌳配音组：</p>
        <p>配音团队：729声工场@729声工场</p>
        <p>配音导演：刘校妤@牛怒牛笑魚</p>
        <p>旁白：家明@家明_HF</p>
        <p>温然/李述：孙路路@孙路路729</p>
        <p>顾昀迟：张福正@歪歪福正了</p>
        """

        candidates = refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro)

        self.assertEqual(
            candidates,
            [
                {"role_name": "温然/李述", "display_name": "孙路路", "account_name": "孙路路729"},
                {"role_name": "顾昀迟", "display_name": "张福正", "account_name": "歪歪福正了"},
            ],
        )

    def test_extracts_candidates_from_plain_cv_section_titles(self) -> None:
        for title in ("配音组", "配音：", "演员组", "演员", "演员组：", "演员：", "CAST", "CV", "✈️𝑪𝑨𝑺𝑻", "ＣＡＳＴ", "𝒄𝒂𝒔𝒕"):
            with self.subTest(title=title):
                intro = f"""
                <p>{title}</p>
                <p>角色甲：甲声优@alias</p>
                <p>角色乙：乙声优</p>
                """

                candidates = refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro)

                self.assertEqual(
                    candidates,
                    [
                        {"role_name": "角色甲", "display_name": "甲声优", "account_name": "alias"},
                        {"role_name": "角色乙", "display_name": "乙声优"},
                    ],
                )

    def test_94831_actor_section_extracts_main_roles_from_preview(self) -> None:
        intro = """
        <p>► 制作组 ◅</p>
        <p>制片人/总导演：青什</p>
        <p>配音导演：刘溪桐</p>
        <p>► 演员组 ◅</p>
        <p>金旭：刘一鸣</p>
        <p>尚扬：马洋</p>
        <p>小刘：张恩泽</p>
        <p>尚扬母亲：陈景妍</p>
        <p>参与配音：阿步 李哎 刘姝辰</p>
        """
        rows = [{
            "sound_id": 13513360,
            "title": "徐徐图之原著|广播剧《金嘉轩去了哪里》第一季 先导剧场：一个人的七夕",
            "intro": intro,
        }]

        self.assertEqual(
            refresh_platform_metadata.collect_missevan_episode_intro_candidates(rows, method="preview"),
            [
                {"role_name": "金旭", "display_name": "刘一鸣"},
                {"role_name": "尚扬", "display_name": "马洋"},
            ],
        )

    def test_actor_section_stops_at_production_heading(self) -> None:
        for title in ("► 演员组 ◅", "► 演员 ◅"):
            with self.subTest(title=title):
                intro = (
                    f"<p>{title}</p><p>金旭：刘一鸣</p>"
                    "<p>► 制作组 ◅</p><p>其他职位：制作人员</p>"
                )
                self.assertEqual(
                    refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro, limit=100),
                    [{"role_name": "金旭", "display_name": "刘一鸣"}],
                )

    def test_96486_styled_cast_extracts_main_roles(self) -> None:
        intro = (
            "<p>✈️𝑺𝑻𝑨𝑭𝑭</p><p>统筹：胖大壮</p>"
            "<p>✈️𝑪𝑨𝑺𝑻</p><p>沈徽明：文森</p><p>索炀：袁铭喆</p>"
            "<p>江同彦：刘思岑</p><p>参与配音：赵哲豪</p>"
        )
        self.assertEqual(refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro), [
            {"role_name": "沈徽明", "display_name": "文森"},
            {"role_name": "索炀", "display_name": "袁铭喆"},
        ])

    def test_styled_staff_heading_stops_cast_without_normalizing_names(self) -> None:
        intro = (
            "<p>✈️𝑪𝑨𝑺𝑻</p><p>角色Ａ：声优Ｂ</p>"
            "<p>✈️𝑺𝑻𝑨𝑭𝑭</p><p>其他职位：制作人员</p>"
        )
        self.assertEqual(refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro), [
            {"role_name": "角色Ａ", "display_name": "声优Ｂ"},
        ])

    def test_extracts_candidates_from_decorated_cv_section_title(self) -> None:
        intro = """
        <p>ﾟ ˖◛⁺配音组☁ ﾟ</p>
        <p>张沉：孙睿扬@Sun睿扬</p>
        <p>程声：云惟一@-云惟一</p>
        <p>参与配音：阿步、姜贺</p>
        <p>ﾟ💦 制作组 ﾟ ˖◛⁺</p>
        <p>配音导演：张馨月</p>
        """

        candidates = refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro)

        self.assertEqual(
            candidates,
            [
                {"role_name": "张沉", "display_name": "孙睿扬", "account_name": "Sun睿扬"},
                {"role_name": "程声", "display_name": "云惟一", "account_name": "-云惟一"},
            ],
        )

    def test_filters_staff_lines_inside_cv_section(self) -> None:
        intro = """
        <p>配音组</p>
        <p>谢岫：吴晛@吴晛Hsien</p>
        <p>配音导演：张馨月</p>
        <p>录音棚：九紫声优团</p>
        <p>录音师：旭阳</p>
        <p>霍无归：云惟一@-云惟一</p>
        """

        candidates = refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro)

        self.assertEqual(
            candidates,
            [
                {"role_name": "谢岫", "display_name": "吴晛", "account_name": "吴晛Hsien"},
                {"role_name": "霍无归", "display_name": "云惟一", "account_name": "-云惟一"},
            ],
        )

    def test_94893_decorated_production_section_stops_before_promotion(self) -> None:
        intro = """
        <p>▷配音组◁</p>
        <p>萧华雍：柯暮卿@柯暮卿</p>
        <p>▷制作组◁</p>
        <p>配音导演：柯暮卿@柯暮卿 阑倾@阑倾-whisper</p>
        <p>宣发：鸡蛋饺子包邮</p>
        """

        candidates = refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro, limit=100)

        self.assertEqual(candidates, [{"role_name": "萧华雍", "display_name": "柯暮卿"}])

    def test_94802_intro_skips_director_and_recording_engineer(self) -> None:
        intro = """
        <p>=配音组=</p>
        <p>配音导演：路知行@路知知 马海燕</p>
        <p>录音师：旭阳</p>
        <p>刑鸣：路知行@路知知</p>
        <p>虞仲夜：郑希@96度希</p>
        <p>刑宏：张震@配音演员张震</p>
        <p>参与配音：孔喆@孔喆4396</p>
        """

        candidates = refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro)

        self.assertEqual(
            candidates,
            [
                {"role_name": "刑鸣", "display_name": "路知行", "account_name": "路知知"},
                {"role_name": "虞仲夜", "display_name": "郑希", "account_name": "96度希"},
            ],
        )

    def test_does_not_extract_role_lines_without_cv_section_title(self) -> None:
        intro = """
        <p>普通简介</p>
        <p>张沉：孙睿扬@Sun睿扬</p>
        <p>配音导演：张馨月</p>
        """

        candidates = refresh_platform_metadata.extract_missevan_intro_cv_candidates(intro)

        self.assertEqual(candidates, [])


class MissevanBatchIntroTests(unittest.TestCase):
    def test_first_episode_intro_matches_drama_title_in_soundstr(self) -> None:
        for soundstr in ("一条大河波浪宽", "原创广播剧《一条大河波浪宽》全一期"):
            with self.subTest(soundstr=soundstr):
                rows = [{"sound_id": 13768778, "title": soundstr,
                         "intro": "<p>=CAST=</p><p>张满仓：唱油条@唱油条</p>"
                                  "<p>何水生：卡修@卡道长</p>"}]

                candidates = refresh_platform_metadata.collect_missevan_episode_intro_candidates(
                    rows, method="first_episode", drama_title="一条大河波浪宽",
                )

                self.assertEqual(candidates, [
                    {"role_name": "张满仓", "display_name": "唱油条"},
                    {"role_name": "何水生", "display_name": "卡修", "account_name": "卡道长"},
                ])

    def test_drama_title_matching_requires_nonempty_matching_title_and_cast_section(self) -> None:
        for drama_title, intro in (
            ("", "<p>CAST</p><p>角色：CV甲</p>"),
            ("另一部剧", "<p>CAST</p><p>角色：CV甲</p>"),
            ("一条大河波浪宽", "<p>角色：CV甲</p>"),
        ):
            with self.subTest(drama_title=drama_title, intro=intro):
                candidates = refresh_platform_metadata.collect_missevan_episode_intro_candidates(
                    [{"sound_id": 1, "title": "一条大河波浪宽", "intro": intro}],
                    method="first_episode", drama_title=drama_title,
                )
                self.assertEqual(candidates, [])

    def test_96794_refresh_extracts_full_episode_without_extra_title_request(self) -> None:
        store = {"96794": {"dramaId": 96794, "title": "一条大河波浪宽", "type": 4,
                           "createTime": "2026.10", "maincvs": [], "cvnames": {}, "cvroles": {}}}
        requester = Mock()
        requester.request_json.side_effect = [
            {"info": {"drama": {"id": 96794, "name": "一条大河波浪宽", "catalog": 89},
                      "cvs": [], "episodes": {"episode": [
                          {"name": "全一期", "soundstr": "一条大河波浪宽", "sound_id": 13768778},
                      ]}}},
            {"info": {"Datas": [
                {"id": 13768778, "soundstr": "一条大河波浪宽",
                 "intro": "<p>=CAST=</p><p>张满仓：唱油条</p><p>何水生：卡修@卡道长</p>"},
                {"id": 13772669, "soundstr": "一条大河波浪宽番外-今生",
                 "intro": "<p>=CAST=</p><p>番外角色：其他CV</p>"},
            ]}},
        ]
        combined_map = {name: {"missevanCvId": cv_id, "displayName": name}
                        for name, cv_id in (("唱油条", 1096), ("卡修", 1166))}
        with (
            patch.object(refresh_platform_metadata, "load_json", side_effect=[store, {}]),
            patch.object(refresh_platform_metadata, "MissevanRequester", return_value=requester),
            patch.object(refresh_platform_metadata, "load_combined_map", return_value=combined_map),
            patch.object(refresh_platform_metadata, "_get_missevan_cv_name_map", return_value={}),
            patch.object(refresh_platform_metadata, "save_missevan_store"),
            patch.object(refresh_platform_metadata, "save_json"),
            patch.object(refresh_platform_metadata, "save_combined_map"),
            patch.object(refresh_platform_metadata, "search_missevan_cv") as search,
            patch("builtins.print"),
        ):
            stats = refresh_platform_metadata.refresh_missevan(
                target_drama_ids={"96794"}, force=True, update_counts=False,
            )

        self.assertEqual(stats["processed"], 1)
        self.assertEqual(store["96794"]["maincvs"], [1096, 1166])
        self.assertEqual(store["96794"]["cvroles"], {"1096": "张满仓", "1166": "何水生"})
        self.assertEqual([call.args[0] for call in requester.request_json.call_args_list], [
            "https://www.missevan.com/dramaapi/getdrama?drama_id=96794",
            "https://www.missevan.com/dramaapi/getdramaepisodedetails?drama_id=96794&p=1&page_size=100",
        ])
        search.assert_not_called()

    def test_target_count_is_four_only_for_all_age(self) -> None:
        self.assertEqual(refresh_platform_metadata.missevan_target_main_cv_count(3), 4)
        self.assertEqual(refresh_platform_metadata.missevan_target_main_cv_count(4), 2)
        self.assertEqual(refresh_platform_metadata.missevan_target_main_cv_count(6), 2)

    def test_fetch_rows_sorts_numeric_ids_dedupes_and_uses_one_request(self) -> None:
        requester = Mock()
        requester.request_json.return_value = {
            "info": {
                "Datas": [
                    {"id": 20, "soundstr": "声展乙", "intro": "乙"},
                    {"id": "10", "soundstr": "声展甲", "intro": "甲"},
                    {"id": 10, "soundstr": "重复", "intro": "重复"},
                    {"id": "bad", "soundstr": "非法", "intro": "非法"},
                ]
            }
        }

        rows = refresh_platform_metadata.fetch_missevan_episode_intro_rows(requester, "94857")

        self.assertEqual([row["sound_id"] for row in rows], [10, 20])
        requester.request_json.assert_called_once_with(
            "https://www.missevan.com/dramaapi/getdramaepisodedetails?drama_id=94857&p=1&page_size=100"
        )

    def test_showcase_uses_first_two_sounds_and_allows_multiple_cvs_per_intro(self) -> None:
        rows = [
            {"sound_id": 10, "title": "声展甲", "intro": "<p>配音组</p><p>角色甲：CV甲</p><p>角色乙：CV乙</p>"},
            {"sound_id": 20, "title": "声展乙", "intro": "<p>配音组</p><p>角色丙：CV丙</p>"},
            {"sound_id": 30, "title": "声展丙", "intro": "<p>配音组</p><p>角色丁：CV丁</p>"},
        ]

        candidates = refresh_platform_metadata.collect_missevan_episode_intro_candidates(rows, method="showcase")

        self.assertEqual([item["display_name"] for item in candidates], ["CV甲", "CV乙"])

    def test_94893_showcases_collect_one_cv_from_each_sound(self) -> None:
        rows = [
            {
                "sound_id": 13080301,
                "title": "声展 · 萧华雍",
                "intro": "<p>▷配音组◁</p><p>萧华雍：柯暮卿@柯暮卿</p><p>▷制作组◁</p><p>宣发：鸡蛋饺子包邮</p>",
            },
            {
                "sound_id": 13085282,
                "title": "声展 · 沈羲和",
                "intro": "<p>▷配音组◁</p><p>沈羲和：醋醋@醋醋cucu</p><p>▷制作组◁</p><p>宣发：鸡蛋饺子包邮</p>",
            },
        ]

        candidates = refresh_platform_metadata.collect_missevan_episode_intro_candidates(rows, method="showcase")

        self.assertEqual(
            candidates,
            [
                {"role_name": "萧华雍", "display_name": "柯暮卿"},
                {"role_name": "沈羲和", "display_name": "醋醋", "account_name": "醋醋cucu"},
            ],
        )

    def test_preview_matches_keywords_and_excludes_existing_names(self) -> None:
        rows = [
            {"sound_id": 10, "title": "先导篇", "intro": "<p>配音组</p><p>角色甲：已有CV</p>"},
            {"sound_id": 20, "title": "主题曲", "intro": "<p>配音组</p><p>角色乙：CV乙</p>"},
            {"sound_id": 30, "title": "kv角色展", "intro": "<p>配音组</p><p>角色丙：CV丙</p>"},
            {"sound_id": 40, "title": "PV预告", "intro": "<p>配音组</p><p>角色丁：CV丁</p>"},
            {"sound_id": 50, "title": "普通正剧", "intro": "<p>配音组</p><p>角色戊：CV戊</p>"},
        ]

        candidates = refresh_platform_metadata.collect_missevan_episode_intro_candidates(
            rows,
            method="preview",
            excluded_names={refresh_platform_metadata.normalize_match("已有CV")},
        )

        self.assertEqual([item["display_name"] for item in candidates], ["CV丙", "CV丁"])

    def test_theme_song_is_not_a_preview_intro(self) -> None:
        self.assertFalse(refresh_platform_metadata.is_missevan_preview_intro_title("《作品》主题曲"))
        candidates = refresh_platform_metadata.collect_missevan_episode_intro_candidates(
            [{"sound_id": 20, "title": "主题曲", "intro": "<p>配音组</p><p>角色乙：CV乙</p>"}],
            method="preview",
        )
        self.assertEqual(candidates, [])

    def test_preview_title_matches_kv_case_insensitively(self) -> None:
        self.assertTrue(refresh_platform_metadata.is_missevan_preview_intro_title("角色KV"))
        self.assertTrue(refresh_platform_metadata.is_missevan_preview_intro_title("角色kv"))

    def test_preview_intro_and_sound_selection_share_title_rules(self) -> None:
        for title in ("概念PV", "【pv】", "角色KV", "角色kv", "先导篇", "主题曲", "预告", "Preview", "第一集"):
            with self.subTest(title=title):
                self.assertEqual(
                    refresh_platform_metadata.is_missevan_preview_intro_title(title),
                    platform_sync.is_missevan_preview_title(title),
                )

    def test_all_age_keeps_direct_cvs_then_fills_showcase_and_preview_to_four(self) -> None:
        combined_map = {}
        node = {
            "type": 3,
            "maincvs": [10],
            "cvnames": {"10": "直接CV"},
            "cvroles": {"10": "直接角色"},
        }
        found_ids = {"声展甲": 11, "声展乙": 12, "预告丙": 13}

        def search(name):
            return {"cv_id": found_ids[name], "display_name": name}

        with patch.object(refresh_platform_metadata, "save_combined_map"):
            after_showcase = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                node,
                "100",
                [
                    {"role_name": "甲", "display_name": "声展甲"},
                    {"role_name": "乙", "display_name": "声展乙"},
                ],
                combined_map=combined_map,
                search_cv=search,
                existing_entries_first=True,
            )
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                after_showcase,
                "100",
                [{"role_name": "丙", "display_name": "预告丙"}],
                combined_map=combined_map,
                search_cv=search,
                existing_entries_first=True,
            )

        self.assertEqual(updated["maincvs"], [10, 11, 12, 13])

    def test_two_intro_stages_preserve_existing_name_only_candidates(self) -> None:
        combined_map = {}
        with patch.object(refresh_platform_metadata, "save_combined_map"):
            after_showcase = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                {"type": 3, "maincvs": [], "cvnames": {}, "cvroles": {}},
                "100",
                [{"role_name": "角色甲", "display_name": "声展甲"}],
                combined_map=combined_map,
                search_cv=Mock(return_value=None),
                existing_entries_first=True,
            )
            updated = refresh_platform_metadata.apply_missevan_intro_cv_fallback(
                after_showcase,
                "100",
                [{"role_name": "角色乙", "display_name": "预告乙"}],
                combined_map=combined_map,
                search_cv=Mock(return_value=None),
                existing_entries_first=True,
            )

        self.assertEqual(updated["fallbackCvNames"], ["声展甲", "预告乙"])
        self.assertEqual(updated["fallbackCvRoles"], {"声展甲": "角色甲", "预告乙": "角色乙"})


class SevenSecondMemoryManualCvTests(unittest.TestCase):
    def test_manual_cast_survives_empty_and_conflicting_platform_cv_lists(self):
        expected_names = {"339335": "没想好.", "330255": "岚夜"}
        expected_roles = {"339335": "陆沉舟", "330255": "沈微雨"}
        with patch.object(refresh_platform_metadata, "_get_missevan_cv_name_map", return_value={}):
            node, entries = refresh_platform_metadata.build_missevan_base_node(
                {"drama": {"id": 97416, "name": "七秒记忆", "catalog": 89}, "cvs": []}, 4,
            )
            self.assertEqual(node["maincvs"], [339335, 330255])
            self.assertEqual(node["cvnames"], expected_names)
            self.assertEqual(node["cvroles"], expected_roles)
            refreshed = refresh_platform_metadata.apply_missevan_main_cv_entries(
                node, "97416", entries,
                [{"cv_id": 9999, "display_name": "无关演员", "role_name": "无关角色"}],
            )
            self.assertEqual(refreshed["maincvs"], [339335, 330255])
            self.assertEqual(refreshed["cvnames"], expected_names)
            self.assertEqual(refreshed["cvroles"], expected_roles)


if __name__ == "__main__":
    unittest.main()

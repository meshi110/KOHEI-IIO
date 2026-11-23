"""都度検索(ask)・文献ライブラリ(search/reindex)の検証。ネットワークには出ない。"""

import contextlib
import io
import json
import re
import tempfile
import unittest
import urllib.parse
from datetime import date
from pathlib import Path

from arthroplasty_watch import archive as archive_mod
from arthroplasty_watch import cli
from arthroplasty_watch.config import Config
from arthroplasty_watch.eutils import EUtilsClient
from arthroplasty_watch.parse import parse_efetch_xml
from arthroplasty_watch.state import SeenStore
from arthroplasty_watch.topics import build_ask_term, get_topic

FIXTURE = Path(__file__).parent / "fixtures" / "efetch_sample.xml"
FIXTURE_XML = FIXTURE.read_text(encoding="utf-8")


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


class FakePubMed:
    """esearch は決められたPMIDを返し、efetch はフィクスチャを返す。"""

    def __init__(self, pmids, count=None):
        self.pmids = pmids
        self.count = count if count is not None else len(pmids)
        self.requests = []

    def __call__(self, request, timeout=None):
        if request.data:
            params = urllib.parse.parse_qs(request.data.decode("utf-8"))
        else:
            params = urllib.parse.parse_qs(urllib.parse.urlparse(request.full_url).query)
        self.requests.append((request.full_url, params))
        if "esearch" in request.full_url:
            retmax = int(params.get("retmax", ["1000"])[0])
            retstart = int(params.get("retstart", ["0"])[0])
            ids = self.pmids[retstart:retstart + retmax]
            return Resp(json.dumps(
                {"esearchresult": {"count": str(self.count), "idlist": ids,
                                   "querytranslation": "TRANSLATED[tiab]"}}).encode())
        return Resp(FIXTURE_XML.encode())


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = Config({
            "NCBI_EMAIL": "test@example.com",
            "VAULT_DIR": f"{self.tmp.name}/vault",
            "STATE_DIR": f"{self.tmp.name}/state",
        })
        self._orig_build = cli._build_client

    def tearDown(self):
        cli._build_client = self._orig_build
        self.tmp.cleanup()

    def use_fake(self, fake):
        cli._build_client = lambda config: EUtilsClient(
            tool=config.tool, email=config.email, rate_per_second=100000,
            opener=fake, sleep=lambda s: None)

    def run_cli(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        args = cli.build_parser().parse_args(argv)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = args.func(args, self.config)
        return code, out.getvalue(), err.getvalue()


class BuildAskTermTest(unittest.TestCase):
    def test_topic_core_and_evidence_are_combined(self):
        term = build_ask_term("kinematic alignment", topic=get_topic("knee"),
                              evidence="high")
        self.assertTrue(term.startswith("(kinematic alignment) AND "))
        self.assertIn(get_topic("knee").core, term)
        self.assertIn("systematic review[pt]", term)
        self.assertTrue(term.endswith("NOT case reports[pt]"))

    def test_rct_level_adds_rct(self):
        term = build_ask_term("x", evidence="rct")
        self.assertIn("randomized controlled trial[pt]", term)
        self.assertIn("meta-analysis[pt]", term)

    def test_any_level_has_no_evidence_filter(self):
        term = build_ask_term("notching", topic=get_topic("shoulder"))
        self.assertNotIn("[pt] OR", term.replace("NOT case reports[pt]", ""))

    def test_case_reports_can_be_included(self):
        term = build_ask_term("x", include_case_reports=True)
        self.assertNotIn("case reports", term)

    def test_empty_query_rejected(self):
        with self.assertRaises(ValueError):
            build_ask_term("   ")

    def test_unknown_evidence_rejected(self):
        with self.assertRaises(ValueError):
            build_ask_term("x", evidence="bogus")


class AskDateRangeTest(unittest.TestCase):
    def test_years(self):
        mindate, maxdate = cli._ask_date_range(5, today=date(2026, 11, 23))
        self.assertEqual(mindate, "2021/11/23")
        # ahead-of-print(号の日付が未来)を落とさないため上限は翌年末。
        self.assertEqual(maxdate, "2027/12/31")

    def test_leap_day(self):
        mindate, _ = cli._ask_date_range(1, today=date(2028, 2, 29))
        self.assertEqual(mindate, "2027/02/28")

    def test_none(self):
        self.assertEqual(cli._ask_date_range(None), (None, None))


class EsearchLimitTest(unittest.TestCase):
    def test_limit_and_sort_are_sent(self):
        fake = FakePubMed([str(i) for i in range(50)], count=5000)
        client = EUtilsClient(tool="t", email="e@example.com", rate_per_second=100000,
                              opener=fake, sleep=lambda s: None)
        result = client.esearch("x", limit=10, sort="pub_date")
        self.assertEqual(result["count"], 5000)
        self.assertEqual(len(result["pmids"]), 10)
        params = fake.requests[0][1]
        self.assertEqual(params["retmax"], ["10"])
        self.assertEqual(params["sort"], ["pub_date"])
        # 上位だけ欲しいので、ページングして全件取りに行かない。
        self.assertEqual(len(fake.requests), 1)


class AskCommandTest(CliTestCase):
    def test_ask_prints_verbatim_abstracts_with_pmids(self):
        self.use_fake(FakePubMed(["40000001", "40000002"], count=321))
        code, out, _ = self.run_cli(["ask", "cementless", "--topic", "knee",
                                     "--evidence", "rct", "--years", "5"])
        self.assertEqual(code, 0)
        self.assertIn("PubMed該当総数: 321件 / 表示: 2件", out)
        self.assertIn("40000001", out)
        self.assertIn("89.4 ± 6.2", out)  # 抄録は原文ママ
        self.assertIn("(cementless) AND", out)  # 検索式が記録される
        self.assertNotIn("チャンネル", out)  # 都度検索にチャンネル概念はない

    def test_ask_shows_pubmed_query_translation(self):
        """自動変換で意図しない展開がないか確認できるよう、実行された式を出す。"""
        self.use_fake(FakePubMed(["40000001"]))
        _, out, _ = self.run_cli(["ask", "x"])
        self.assertIn("PubMedが実際に実行した式", out)
        self.assertIn("TRANSLATED[tiab]", out)

    def test_ask_does_not_touch_weekly_state(self):
        """都度検索は週次の差分抽出に影響してはならない。"""
        self.use_fake(FakePubMed(["40000001"]))
        self.run_cli(["ask", "x", "--topic", "knee"])
        store = SeenStore(self.config.state_path("knee")).load()
        self.assertEqual(len(store), 0)
        self.assertEqual(archive_mod.count_library(self.config.state_dir), {})

    def test_ask_brief(self):
        self.use_fake(FakePubMed(["40000001"]))
        _, out, _ = self.run_cli(["ask", "x", "--brief"])
        self.assertIn("1. PMID 40000001 | 2026 | J Arthroplasty", out)
        self.assertNotIn("89.4 ± 6.2", out)

    def test_ask_json(self):
        self.use_fake(FakePubMed(["40000003"]))
        _, out, _ = self.run_cli(["ask", "x", "--format", "json"])
        payload = json.loads(out)
        self.assertEqual(payload["articles"][0]["pmid"], "40000003")
        self.assertIn("72-year-old patient", payload["articles"][0]["abstract"])

    def test_ask_save_writes_to_topic_question_folder(self):
        self.use_fake(FakePubMed(["40000001"]))
        Path(self.config.vault_dir).mkdir(parents=True)
        self.run_cli(["ask", "kinematic alignment", "--topic", "knee", "--save"])
        saved = list((self.config.ask_output_dir(get_topic("knee"))).glob("*.md"))
        self.assertEqual(len(saved), 1)
        self.assertIn("kinematic-alignment", saved[0].name)

    def test_ask_no_hits(self):
        self.use_fake(FakePubMed([], count=0))
        code, out, _ = self.run_cli(["ask", "nonexistent topic"])
        self.assertEqual(code, 0)
        self.assertIn("(該当なし)", out)


class LibrarySearchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        articles = {a.pmid: a for a in parse_efetch_xml(FIXTURE_XML)}
        archive_mod.library(self.state, "knee").append(
            [articles["40000001"], articles["40000002"]], retrieved_on="2026-11-23")
        archive_mod.library(self.state, "shoulder").append(
            [articles["40000002"], articles["40000003"]], retrieved_on="2026-11-23")

    def tearDown(self):
        self.tmp.cleanup()

    def test_all_words_must_match(self):
        hits = archive_mod.search_library(self.state, "cementless knee")
        self.assertEqual([h["pmid"] for h in hits], ["40000001"])
        self.assertEqual(archive_mod.search_library(self.state, "cementless shoulder"), [])

    def test_quoted_phrase(self):
        hits = archive_mod.search_library(self.state, '"reverse shoulder arthroplasty"')
        self.assertEqual([h["pmid"] for h in hits], ["40000003"])

    def test_publication_type_is_searchable(self):
        hits = archive_mod.search_library(self.state, '"randomized controlled trial"')
        self.assertEqual([h["pmid"] for h in hits], ["40000001"])

    def test_duplicates_merged_across_topics(self):
        hits = archive_mod.search_library(self.state, "Registerdaten")
        self.assertEqual(len(hits), 1)
        self.assertEqual(sorted(hits[0]["_topics"]), ["knee", "shoulder"])

    def test_newest_first(self):
        hits = archive_mod.search_library(self.state, "arthroplasty")
        years = [archive_mod.year_key(h) for h in hits]
        self.assertEqual(years, sorted(years, reverse=True))

    def test_topic_filter(self):
        hits = archive_mod.search_library(self.state, "arthroplasty", topic_ids=["knee"])
        self.assertTrue(all("knee" in h["_topics"] for h in hits))
        self.assertNotIn("40000003", [h["pmid"] for h in hits])

    def test_year_key_handles_medline_dates(self):
        self.assertEqual(archive_mod.year_key({"year": "2025 Nov-Dec"}), 2025)
        self.assertEqual(archive_mod.year_key({"year": "記載なし"}), 0)


class MembershipPubMed:
    """トピック判定の問い合わせ ((core) AND (... [uid] OR ...)) に、PubMedと同じく
    「指定PMIDのうちトピックに属するもの」だけを返す偽サーバ。efetch はフィクスチャ。"""

    def __init__(self, members_by_core):
        # {コアブロック文字列: 属するPMIDの集合}
        self.members_by_core = members_by_core
        self.requests = []

    def __call__(self, request, timeout=None):
        if request.data:
            params = urllib.parse.parse_qs(request.data.decode("utf-8"))
        else:
            params = urllib.parse.parse_qs(urllib.parse.urlparse(request.full_url).query)
        self.requests.append((request, params))
        if "esearch" in request.full_url:
            term = params["term"][0]
            asked = re.findall(r"(\d+)\[uid\]", term)
            members = set()
            for core, pmids in self.members_by_core.items():
                if core in term:
                    members = pmids
            ids = [pmid for pmid in asked if pmid in members]
            return Resp(json.dumps(
                {"esearchresult": {"count": str(len(ids)), "idlist": ids}}).encode())
        return Resp(FIXTURE_XML.encode())


class SearchAndReindexCommandTest(CliTestCase):
    def setUp(self):
        super().setUp()
        self.knee_core = get_topic("knee").core
        self.shoulder_core = get_topic("shoulder").core
        # 40000001 は膝の文献、40000003 は肩の文献、40000002 はどちらにも属さない。
        self.fake = MembershipPubMed({
            self.knee_core: {"40000001"},
            self.shoulder_core: {"40000003"},
        })

    def _seed_legacy_mixed_state(self):
        """旧構成の移行と同じく、膝と肩に同じ取得済みPMIDが入っている状態。"""
        for topic_id in ("knee", "shoulder"):
            store = SeenStore(self.config.state_path(topic_id))
            for pmid in ("40000001", "40000002", "40000003"):
                store.mark_seen(pmid, "2026-07-25", {"A"})
            store.save()

    def test_search_on_empty_library_explains_next_step(self):
        _, out, _ = self.run_cli(["search", "anything"])
        self.assertIn("reindex", out)

    def test_reindex_adds_only_papers_that_pubmed_assigns_to_the_topic(self):
        self._seed_legacy_mixed_state()
        self.use_fake(self.fake)
        self.run_cli(["reindex", "--topics", "knee", "shoulder"])

        knee = archive_mod.library(self.config.state_dir, "knee")
        shoulder = archive_mod.library(self.config.state_dir, "shoulder")
        self.assertEqual(knee.existing_pmids(), {"40000001"})
        self.assertEqual(shoulder.existing_pmids(), {"40000003"})

        record = next(knee.iter_records())
        self.assertEqual(record["channels"], ["A"])  # 取得時のチャンネルを引き継ぐ
        self.assertIn("89.4 ± 6.2", record["abstract"])

    def test_reindex_prunes_a_polluted_library_and_keeps_a_backup(self):
        """前回の reindex で肩のライブラリに膝の文献が混ざった状態を修復する。"""
        self._seed_legacy_mixed_state()
        articles = {a.pmid: a for a in parse_efetch_xml(FIXTURE_XML)}
        shoulder = archive_mod.library(self.config.state_dir, "shoulder")
        shoulder.append(list(articles.values()), retrieved_on="2026-11-23")
        self.assertEqual(shoulder.count(), 3)

        self.use_fake(self.fake)
        _, out, _ = self.run_cli(["reindex", "--topics", "shoulder"])

        self.assertEqual(shoulder.existing_pmids(), {"40000003"})
        self.assertIn("トピック外の 2件をライブラリから除外", out)
        backup = shoulder.path.with_name(shoulder.path.name + ".bak")
        self.assertEqual(archive_mod.CaseArchive(backup).count(), 3)

    def test_reindex_is_idempotent(self):
        self._seed_legacy_mixed_state()
        self.use_fake(self.fake)
        self.run_cli(["reindex", "--topics", "knee"])
        _, out, _ = self.run_cli(["reindex", "--topics", "knee"])
        self.assertNotIn("を追加", out)
        self.assertNotIn("除外 (", out)
        self.assertEqual(
            archive_mod.library(self.config.state_dir, "knee").existing_pmids(),
            {"40000001"})

    def test_membership_query_is_sent_by_post(self):
        """PMIDを多数含む長い式になるためPOSTで送る。"""
        self._seed_legacy_mixed_state()
        self.use_fake(self.fake)
        self.run_cli(["reindex", "--topics", "knee"])
        esearches = [(r, prm) for r, prm in self.fake.requests if "esearch" in r.full_url]
        self.assertTrue(esearches)
        for request, params in esearches:
            self.assertIsNotNone(request.data)
            self.assertIn("[uid]", params["term"][0])

    def test_reindex_dry_run_writes_nothing(self):
        self._seed_legacy_mixed_state()
        articles = {a.pmid: a for a in parse_efetch_xml(FIXTURE_XML)}
        shoulder = archive_mod.library(self.config.state_dir, "shoulder")
        shoulder.append(list(articles.values()), retrieved_on="2026-11-23")

        self.use_fake(self.fake)
        _, out, _ = self.run_cli(["reindex", "--topics", "shoulder", "--dry-run"])
        self.assertIn("除外予定 2件", out)
        self.assertEqual(shoulder.count(), 3)
        self.assertFalse(shoulder.path.with_name(shoulder.path.name + ".bak").exists())

    def test_search_after_reindex(self):
        self._seed_legacy_mixed_state()
        self.use_fake(self.fake)
        self.run_cli(["reindex", "--topics", "knee"])
        _, out, _ = self.run_cli(["search", "cementless", "--topics", "knee"])
        self.assertIn("PMID 40000001", out)


class WeeklyRunFillsLibraryTest(CliTestCase):
    def test_run_adds_fetched_articles_to_library(self):
        self.use_fake(FakePubMed(["40000001", "40000003"]))
        self.run_cli(["run", "--topics", "knee", "--create-vault"])
        lib = archive_mod.library(self.config.state_dir, "knee")
        self.assertEqual(lib.existing_pmids(), {"40000001", "40000003"})



class EsearchPaginationRobustnessTest(unittest.TestCase):
    """サーバが総数より少なく返す・同じページを返す場合でも重複させない。"""

    def _client(self, opener):
        return EUtilsClient(tool="t", email="e@example.com", rate_per_second=100000,
                            opener=opener, sleep=lambda s: None)

    def test_short_page_ends_pagination(self):
        fake = FakePubMed(["1", "2"], count=321)
        result = self._client(fake).esearch("x", limit=20)
        self.assertEqual(result["pmids"], ["1", "2"])
        self.assertEqual(len(fake.requests), 1)

    def test_repeated_page_is_not_duplicated(self):
        page = json.dumps({"esearchresult": {"count": "5000",
                                             "idlist": [str(i) for i in range(1000)]}})

        def same_page(request, timeout=None):
            return Resp(page.encode())

        result = self._client(same_page).esearch("x")
        self.assertEqual(len(result["pmids"]), 1000)
        self.assertEqual(len(set(result["pmids"])), 1000)

if __name__ == "__main__":
    unittest.main()

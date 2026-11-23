"""文献の保管庫(JSONL)。

2種類ある:
  - 症例報告の保管庫 case_reports_<topic>.jsonl
      チャンネルCで拾った症例報告を捨てずに蓄積し、
      「◯◯の症例報告はあるか?」に答えられるようにする。
  - 文献ライブラリ library_<topic>.jsonl
      週次取得・遡り取得で集めた全文献(抄録を含む)。
      専門AI(膝・肩)がローカルの蓄積から根拠を引くために使う。

vault側のMarkdownはObsidianで、こちらはCLIで検索できる。
記録はPubMedから取得した内容そのもので、要約・改変はしない。
"""

import json
import os
import re
import shlex
from pathlib import Path

LIBRARY_PREFIX = "library_"
CASE_PREFIX = "case_reports_"


def _query_terms(query):
    """検索語を分割する。"..." で囲むと語句として扱う。"""
    query = (query or "").strip()
    if not query:
        return []
    try:
        terms = shlex.split(query)
    except ValueError:
        # 引用符の対応が取れていない場合は単純に空白で分割する。
        terms = query.split()
    return [t.lower() for t in terms if t.strip()]


def _haystack(record):
    return " ".join(
        [
            str(record.get("title", "")),
            str(record.get("abstract", "")),
            str(record.get("journal", "")),
            " ".join(record.get("keywords", []) or []),
            " ".join(record.get("publication_types", []) or []),
            " ".join(
                other.get("text", "")
                for other in (record.get("other_abstracts") or [])
            ),
        ]
    ).lower()


def year_key(record):
    """並べ替え用の年。"2025 Nov-Dec" のような表記からも先頭の西暦を取る。"""
    match = re.search(r"(19|20)\d{2}", str(record.get("year", "")))
    return int(match.group(0)) if match else 0


class CaseArchive:
    def __init__(self, path):
        self.path = Path(path)

    def existing_pmids(self):
        pmids = set()
        for record in self.iter_records():
            pmid = record.get("pmid")
            if pmid:
                pmids.add(pmid)
        return pmids

    def iter_records(self):
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except ValueError:
                    # 壊れた行は飛ばす(保管庫全体を落とさない)。
                    continue

    def append(self, articles, retrieved_on):
        """新規の症例報告を追記する。既に保管済みのPMIDは追記しない。"""
        if not articles:
            return 0
        known = self.existing_pmids()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        with self.path.open("a", encoding="utf-8") as handle:
            for article in articles:
                if article.pmid in known:
                    continue
                record = article.to_dict()
                record["retrieved_on"] = retrieved_on
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                known.add(article.pmid)
                written += 1
        return written

    def search(self, query, limit=20):
        """タイトル・抄録・キーワード・雑誌名・publication type の検索。

        空白で区切った語をすべて含むものを返す(大文字小文字を無視)。
        "..." で囲んだ部分は語句として扱う。limit=None で全件。
        """
        terms = _query_terms(query)
        if not terms:
            return []
        hits = []
        for record in self.iter_records():
            haystack = _haystack(record)
            if all(term in haystack for term in terms):
                hits.append(record)
                if limit is not None and len(hits) >= limit:
                    break
        return hits

    def count(self):
        return sum(1 for _ in self.iter_records())

    def retain(self, keep_pmids):
        """keep_pmids に含まれる記録だけを残す。元のファイルは .bak に退避する。

        削除した件数を返す。書き換えは一時ファイル経由で原子的に行う。
        """
        if not self.path.exists():
            return 0
        records = list(self.iter_records())
        kept = [r for r in records if r.get("pmid") in keep_pmids]
        removed = len(records) - len(kept)
        if removed == 0:
            return 0
        backup = self.path.with_name(self.path.name + ".bak")
        backup.write_bytes(self.path.read_bytes())
        tmp = self.path.with_name(self.path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            for record in kept:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        os.replace(tmp, self.path)
        return removed


def all_archives(state_dir):
    """state_dir 内のすべての症例報告保管庫(移行済みの旧保管庫を含む)。"""
    return [CaseArchive(path) for path in sorted(state_dir.glob(f"{CASE_PREFIX}*.jsonl"))]


# --- 文献ライブラリ -------------------------------------------------------


def library(state_dir, topic_id):
    return CaseArchive(Path(state_dir) / f"{LIBRARY_PREFIX}{topic_id}.jsonl")


def library_topic_ids(state_dir):
    return [
        path.stem[len(LIBRARY_PREFIX):]
        for path in sorted(Path(state_dir).glob(f"{LIBRARY_PREFIX}*.jsonl"))
    ]


def search_library(state_dir, query, topic_ids=None, limit=20):
    """文献ライブラリを検索し、新しい順に返す。

    複数トピックに同じPMIDがある場合は1件にまとめ、該当トピックを _topics に列挙する。
    """
    ids = topic_ids or library_topic_ids(state_dir)
    merged = {}
    for topic_id in ids:
        for record in library(state_dir, topic_id).search(query, limit=None):
            pmid = record.get("pmid")
            if not pmid:
                continue
            if pmid in merged:
                merged[pmid]["_topics"].append(topic_id)
            else:
                item = dict(record)
                item["_topics"] = [topic_id]
                merged[pmid] = item
    hits = sorted(merged.values(), key=year_key, reverse=True)
    return hits[:limit] if limit is not None else hits


def count_library(state_dir):
    return {tid: library(state_dir, tid).count() for tid in library_topic_ids(state_dir)}


def search_all(state_dir, query, limit=20):
    """全トピックの保管庫を横断検索する。"""
    hits = []
    for archive in all_archives(state_dir):
        topic_id = archive.path.stem.replace(CASE_PREFIX, "")
        for record in archive.search(query, limit=limit):
            record = dict(record)
            record["_topic"] = topic_id
            hits.append(record)
            if len(hits) >= limit:
                return hits
    return hits


def count_all(state_dir):
    return {
        archive.path.stem.replace(CASE_PREFIX, ""): archive.count()
        for archive in all_archives(state_dir)
    }

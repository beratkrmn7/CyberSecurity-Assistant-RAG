"""Değerlendirme setinin ve kurulum orkestratörünün testleri.

Retrieval mantığı sahte bir `get_top_chunks` ile sürülüyor: ne embedding ne de
sohbet modeli yükleniyor. Amaç ölçümün *kurallarını* doğrulamak — gerçek
retrieval kalitesini `python scripts/eval_knowledge_retrieval.py` ölçüyor.
"""

import json

import pytest

from scripts import build_knowledge_base
from scripts import eval_knowledge_retrieval as ev
from src import knowledge_base as kb


def _result(source_type, source_id="X", text="metin", metadata=None, score=0.9):
    return {
        "score": score,
        "source": "kaynak",
        "source_id": source_id,
        "source_type": source_type,
        "severity": None,
        "metadata": metadata or {},
        "text": text,
        "passes_threshold": True,
    }


# ── Değerlendirme seti ───────────────────────────────────────────
def test_eval_set_covers_every_required_question():
    ids = {case["id"] for case in ev.EVAL_SET}

    assert ids == {
        "apache-critical",
        "windows-known-exploited",
        "ransomware-cves",
        "lazarus-attack-techniques",
        "zero-day-exploitation",
        "phishing-techniques",
    }


def test_eval_cases_are_well_formed():
    for case in ev.EVAL_SET:
        assert case["question"].strip()
        assert case["expected_source_types"], f"{case['id']} beklenen kategori taşımalı"
        # Her soru en az bir doğrulama ölçütü tanımlamalı; yoksa "kategori
        # eşleşti" demek fazla gevşek bir geçme koşulu olurdu.
        assert {"expect_text", "expect_source_id", "expect_metadata"} & set(case), case["id"]


def test_ransomware_question_only_accepts_kev_records():
    case = next(c for c in ev.EVAL_SET if c["id"] == "ransomware-cves")

    assert case["expected_source_types"] == (kb.SOURCE_TYPE_KEV,)
    assert case["expect_metadata"] == ("known_ransomware", True)


def test_lazarus_question_requires_the_mitre_group_id():
    case = next(c for c in ev.EVAL_SET if c["id"] == "lazarus-attack-techniques")

    assert "G0032" in case["expect_source_id"]
    assert kb.SOURCE_TYPE_ATTACK in case["expected_source_types"]


# ── judge() kuralları ────────────────────────────────────────────
def test_judge_fails_when_nothing_passes_the_threshold():
    case = {"expected_source_types": (kb.SOURCE_TYPE_KEV,)}

    passed, reason = ev.judge(case, [])

    assert passed is False
    assert "eşiği geçen sonuç yok" in reason


def test_judge_fails_when_the_category_is_wrong():
    case = {"expected_source_types": (kb.SOURCE_TYPE_KEV,)}

    passed, reason = ev.judge(case, [_result(kb.SOURCE_TYPE_NVD)])

    assert passed is False
    assert kb.SOURCE_TYPE_NVD in reason


def test_judge_requires_the_ransomware_metadata_not_just_the_category():
    """Doğru kategoriden gelmek yetmez; fidye yazılımı işareti de olmalı."""
    case = {
        "expected_source_types": (kb.SOURCE_TYPE_KEV,),
        "expect_metadata": ("known_ransomware", True),
    }

    unmarked = _result(kb.SOURCE_TYPE_KEV, metadata={"known_ransomware": False})
    marked = _result(kb.SOURCE_TYPE_KEV, metadata={"known_ransomware": True})

    assert ev.judge(case, [unmarked])[0] is False
    assert ev.judge(case, [marked])[0] is True


def test_judge_requires_the_expected_source_id():
    case = {
        "expected_source_types": (kb.SOURCE_TYPE_ATTACK,),
        "expect_source_id": ("G0032",),
    }

    assert ev.judge(case, [_result(kb.SOURCE_TYPE_ATTACK, source_id="G0007")])[0] is False
    assert ev.judge(
        case, [_result(kb.SOURCE_TYPE_ATTACK, source_id="G0032-technique-1")]
    )[0] is True


def test_judge_requires_one_of_the_expected_terms():
    case = {
        "expected_source_types": (kb.SOURCE_TYPE_NVD,),
        "expect_text": ("apache", "log4j"),
    }

    assert ev.judge(case, [_result(kb.SOURCE_TYPE_NVD, text="Windows zafiyeti")])[0] is False
    assert ev.judge(case, [_result(kb.SOURCE_TYPE_NVD, text="Apache HTTP Server")])[0] is True


def test_judge_only_checks_results_from_the_expected_category():
    """Beklenen terim yanlış kategorideki bir sonuçta geçiyorsa sayılmamalı."""
    case = {
        "expected_source_types": (kb.SOURCE_TYPE_KEV,),
        "expect_text": ("apache",),
    }
    results = [
        _result(kb.SOURCE_TYPE_KEV, text="başka bir konu"),
        _result(kb.SOURCE_TYPE_NVD, text="Apache HTTP Server"),
    ]

    assert ev.judge(case, results)[0] is False


# ── evaluate() eşiği uyguluyor mu ────────────────────────────────
def test_evaluate_ignores_results_below_the_threshold():
    """Eşiğin altındaki sonuç uygulamada kullanılmıyor; ölçüm de saymamalı."""
    case = {
        "id": "x",
        "question": "soru",
        "expected_source_types": (kb.SOURCE_TYPE_KEV,),
        "expect_text": ("ransomware",),
    }

    def fake_get_top_chunks(question, top_k=5):
        return [(0.30, "cisa-kev", "CVE-1", None, "ransomware kaydı")]

    result = ev.evaluate(
        case,
        {("cisa-kev", "CVE-1"): (kb.SOURCE_TYPE_KEV, {})},
        top_k=2,
        min_score=0.42,
        inspect_k=5,
        get_top_chunks=fake_get_top_chunks,
    )

    assert result["passed"] is False
    assert result["effective_results"] == 0
    # Teşhis için sonuç yine listelenmeli, sadece geçme koşuluna girmemeli.
    assert result["results"][0]["passes_threshold"] is False


def test_evaluate_only_considers_the_first_top_k_results():
    case = {
        "id": "x",
        "question": "soru",
        "expected_source_types": (kb.SOURCE_TYPE_KEV,),
    }

    def fake_get_top_chunks(question, top_k=5):
        return [
            (0.90, "nvd", "CVE-1", None, "alakasız"),
            (0.80, "nvd", "CVE-2", None, "alakasız"),
            (0.70, "cisa-kev", "CVE-3", None, "doğru kategori ama üçüncü sırada"),
        ]

    index = {
        ("nvd", "CVE-1"): (kb.SOURCE_TYPE_NVD, {}),
        ("nvd", "CVE-2"): (kb.SOURCE_TYPE_NVD, {}),
        ("cisa-kev", "CVE-3"): (kb.SOURCE_TYPE_KEV, {}),
    }

    result = ev.evaluate(
        case, index, top_k=2, min_score=0.42, inspect_k=5,
        get_top_chunks=fake_get_top_chunks,
    )

    assert result["passed"] is False, "TOP_K=2 iken üçüncü sonuç uygulamaya hiç ulaşmıyor"
    assert len(result["results"]) == 3, "teşhis çıktısı yine de hepsini göstermeli"


def test_evaluate_reports_score_source_and_category_for_every_result():
    case = {"id": "x", "question": "soru", "expected_source_types": (kb.SOURCE_TYPE_NVD,)}

    def fake_get_top_chunks(question, top_k=5):
        return [(0.55, "nvd", "CVE-1", "HIGH", "bir açıklama")]

    result = ev.evaluate(
        case, {("nvd", "CVE-1"): (kb.SOURCE_TYPE_NVD, {})},
        top_k=2, min_score=0.42, inspect_k=5, get_top_chunks=fake_get_top_chunks,
    )

    row = result["results"][0]
    assert row["score"] == 0.55
    assert row["source"] == "nvd"
    assert row["source_id"] == "CVE-1"
    assert row["source_type"] == kb.SOURCE_TYPE_NVD
    assert row["severity"] == "HIGH"
    assert row["preview"]


def test_load_metadata_index_reads_source_type_and_metadata(tmp_path):
    db_path = str(tmp_path / "kb.db")
    connection = kb.connect(db_path)
    try:
        kb.init_db(connection)
        kb.insert_chunk(
            connection, "cisa-kev", "CVE-1", None, "metin", [0.1], "cisa-kev::CVE-1",
            source_type=kb.SOURCE_TYPE_KEV, metadata={"known_ransomware": True},
        )
        connection.commit()
    finally:
        connection.close()

    index = ev.load_metadata_index(db_path)

    assert index[("cisa-kev", "CVE-1")] == (kb.SOURCE_TYPE_KEV, {"known_ransomware": True})


# ── build_knowledge_base ─────────────────────────────────────────
def test_count_json_sums_the_requested_keys(tmp_path):
    path = tmp_path / "attack.json"
    path.write_text(
        json.dumps({"groups": [1, 2], "techniques": [1], "relationships": [1, 2, 3]}),
        encoding="utf-8",
    )

    assert build_knowledge_base._count_json(str(path), "groups", "techniques") == 3
    assert build_knowledge_base._count_json(str(path), "relationships") == 3


def test_count_json_returns_none_for_missing_or_broken_files(tmp_path):
    assert build_knowledge_base._count_json(str(tmp_path / "yok.json"), "a") is None

    broken = tmp_path / "bozuk.json"
    broken.write_text("{bozuk", encoding="utf-8")
    assert build_knowledge_base._count_json(str(broken), "a") is None


def test_build_parser_accepts_the_documented_workflow():
    args = build_knowledge_base.build_parser().parse_args(
        ["--fetch-nvd", "--fetch-kev", "--fetch-attack", "--download-reports", "--reset"]
    )

    assert args.fetch_nvd and args.fetch_kev and args.fetch_attack
    assert args.download_reports and args.reset


def test_build_without_fetch_flags_does_not_touch_the_network(monkeypatch):
    """Bayrak verilmezse hiçbir indirici çağrılmamalı."""
    for name in ("fetch_nvd", "fetch_cisa_kev", "fetch_mitre_attack", "download_public_reports"):
        module = getattr(build_knowledge_base, name)

        def _forbidden(argv=None, _name=name):
            raise AssertionError(f"{_name} çağrılmamalıydı")

        monkeypatch.setattr(module, "main", _forbidden)

    monkeypatch.setattr(
        build_knowledge_base.ingest_data,
        "execute",
        lambda args: {"sources": {}, "pdfs": None, "counts": {"total": 0}, "backup": None},
    )

    assert build_knowledge_base.main([]) == 0


def test_build_reports_a_failed_source_without_stopping(monkeypatch, capsys):
    monkeypatch.setattr(build_knowledge_base.fetch_nvd, "main", lambda argv=None: 1)
    monkeypatch.setattr(
        build_knowledge_base.ingest_data,
        "execute",
        lambda args: {"sources": {}, "pdfs": None, "counts": {"total": 7}, "backup": None},
    )

    code = build_knowledge_base.main(["--fetch-nvd"])
    output = capsys.readouterr().out

    assert code == 1, "başarısız kaynak çıkış koduna yansımalı"
    assert "Başarısız kaynaklar: 1" in output
    assert "Toplam chunk: 7" in output, "ingest yine de çalışmalı ve raporlanmalı"


@pytest.mark.parametrize(
    "heading",
    [
        "Kaynak başına indirilen kayıt",
        "Eklenen / tekrar nedeniyle atlanan",
        "Toplam chunk",
        "Kaynak sayıları",
        "Severity sayıları",
        "Başarısız kaynaklar",
        "Toplam süre",
    ],
)
def test_build_report_contains_every_required_section(monkeypatch, capsys, heading):
    monkeypatch.setattr(
        build_knowledge_base.ingest_data,
        "execute",
        lambda args: {
            "sources": {"NVD CVE": {"total": 3, "inserted": 3, "duplicates": 0}},
            "pdfs": {"total": 2, "inserted": 2, "duplicates": 0, "files": 1},
            "counts": {
                "total": 5,
                "by_source": {"nvd": 3, "rapor.pdf": 2},
                "by_source_type": {"nvd-cve": 3, "report-pdf": 2},
                "by_severity": {"CRITICAL": 3, "NONE": 2},
            },
            "backup": None,
        },
    )

    build_knowledge_base.main([])

    assert heading in capsys.readouterr().out

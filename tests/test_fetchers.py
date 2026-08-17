"""İndiricilerin ağa çıkmadan test edilmesi.

Her HTTP çağrısı sahte; üstelik `block_network` fixture'ı gerçek `requests.get`
çağrısını hata hâline getiriyor, yani yanlışlıkla ağa çıkan bir kod yolu testi
geçmek yerine düşürüyor. CI'da ne ağ ne model var.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from scripts import fetch_cisa_kev, fetch_mitre_attack, fetch_nvd
from src import http_fetch
from src.knowledge_chunks import attack_relationship_chunks, kev_chunks, nvd_chunks

UTC = timezone.utc


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    """Gerçek ağ çağrısı yapan bir test sessizce geçmesin."""

    def _forbidden(*args, **kwargs):
        raise AssertionError("test sırasında gerçek ağ çağrısı yapıldı")

    monkeypatch.setattr(http_fetch.requests, "get", _forbidden)


# ── Sahte HTTP ───────────────────────────────────────────────────
class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("gövde JSON değil")
        return self._payload


class FakeSession:
    """Sırayla verilen yanıtları döndürür ve çağrıları kaydeder."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None, stream=False):
        self.calls.append({"url": url, "params": params or {}, "headers": headers or {}})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


# ── http_fetch ───────────────────────────────────────────────────
def test_get_retries_retryable_status_then_succeeds():
    session = FakeSession([FakeResponse(503), FakeResponse(503), FakeResponse(200, {"ok": True})])
    slept = []

    response = http_fetch.get(
        "https://example.invalid/a", session=session, sleep=slept.append, backoff_base=1.0
    )

    assert response.status_code == 200
    assert len(session.calls) == 3
    assert len(slept) == 2, "iki başarısız denemeden sonra iki kez beklenmeli"
    assert slept[1] > slept[0], "geri çekilme üstel olmalı"


def test_get_does_not_retry_permanent_errors():
    session = FakeSession([FakeResponse(404)])

    with pytest.raises(http_fetch.FetchError, match="404"):
        http_fetch.get("https://example.invalid/a", session=session, sleep=lambda s: None)

    assert len(session.calls) == 1, "404 tekrar denenmemeli"


def test_get_honours_retry_after_header():
    session = FakeSession([FakeResponse(429, headers={"Retry-After": "7"}), FakeResponse(200, {})])
    slept = []

    http_fetch.get("https://example.invalid/a", session=session, sleep=slept.append)

    assert slept == [7.0]


def test_get_gives_up_after_all_retries():
    session = FakeSession([FakeResponse(503) for _ in range(3)])

    with pytest.raises(http_fetch.FetchError, match="denemenin hepsi başarısız"):
        http_fetch.get(
            "https://example.invalid/a", session=session, retries=2, sleep=lambda s: None
        )


# ── log(): yazılamayan karakter çıktıyı düşürmemeli ──────────────
# Ölçülen vaka: `scripts/eval_knowledge_retrieval.py` bir CTI raporundan gelen
# Wingdings madde imini (``) basmaya çalışırken Windows konsolunun cp1254
# kodlamasında `UnicodeEncodeError` alıyor ve **değerlendirmenin tamamı**
# çöküyordu. Bir kodlama ayrıntısı ölçümü engellememeli.

class LimitedEncodingStream:
    """Yalnızca cp1254'ün kodlayabildiği karakterleri kabul eden akış."""

    encoding = "cp1254"

    def __init__(self):
        self.written = []

    def write(self, text):
        text.encode(self.encoding)  # kodlanamazsa UnicodeEncodeError
        self.written.append(text)

    def flush(self):
        pass


def test_log_replaces_characters_the_console_cannot_encode():
    stream = LimitedEncodingStream()

    http_fetch.log("Apache CVE  madde imi", stream=stream)

    çıktı = "".join(stream.written)
    assert "Apache CVE" in çıktı, "satır tamamen kaybolmamalı"
    assert "" not in çıktı
    assert "?" in çıktı


def test_log_leaves_encodable_output_untouched():
    """Yedek yol yalnızca istisnada çalışmalı; normal çıktı birebir aynı kalmalı."""
    stream = LimitedEncodingStream()

    http_fetch.log("Türkçe çıktı bozulmamalı: şığüöç", stream=stream)

    assert "".join(stream.written).startswith("Türkçe çıktı bozulmamalı: şığüöç")


def test_write_json_atomic_leaves_no_temporary_file(tmp_path):
    target = tmp_path / "veri.json"
    http_fetch.write_json_atomic(str(target), {"a": 1})

    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}
    assert list(tmp_path.glob("*.tmp-*")) == [], "geçici dosya silinmeli"


# ── NVD: tarih pencereleri ───────────────────────────────────────
def test_date_windows_never_exceed_the_nvd_limit():
    end = datetime(2026, 7, 27, tzinfo=UTC)
    start = end - timedelta(days=730)  # ~24 ay

    windows = fetch_nvd.date_windows(start, end)

    assert len(windows) == 7, "730 gün, 120 günlük dilimlerle 7 parçaya bölünmeli"
    for window_start, window_end in windows:
        span = (window_end - window_start).days
        assert span <= fetch_nvd.MAX_WINDOW_DAYS, f"{span} gün > 120 gün sınırı"


def test_date_windows_start_from_the_most_recent_period():
    end = datetime(2026, 7, 27, tzinfo=UTC)
    windows = fetch_nvd.date_windows(end - timedelta(days=300), end)

    assert windows[0][1] == end, "ilk dilim en güncel olmalı"
    assert windows[-1][0] == end - timedelta(days=300)
    # Dilimler çakışmamalı: her dilim bir öncekinin başlangıcından önce bitmeli.
    for earlier, later in zip(windows, windows[1:]):
        assert later[1] < earlier[0]


def test_date_windows_rejects_a_window_longer_than_the_api_allows():
    end = datetime(2026, 7, 27, tzinfo=UTC)
    with pytest.raises(ValueError, match="120"):
        fetch_nvd.date_windows(end - timedelta(days=400), end, window_days=200)


# ── NVD: sayfalama ───────────────────────────────────────────────
def _cve(identifier, severity="CRITICAL", status="Analyzed", description="Bir zafiyet."):
    return {
        "cve": {
            "id": identifier,
            "vulnStatus": status,
            "published": "2026-01-01T00:00:00.000",
            "lastModified": "2026-01-02T00:00:00.000",
            "descriptions": [{"lang": "en", "value": description}],
            "metrics": {
                "cvssMetricV31": [
                    {
                        "type": "Primary",
                        "cvssData": {
                            "version": "3.1",
                            "baseScore": 9.8,
                            "baseSeverity": severity,
                            "vectorString": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H",
                        },
                    }
                ]
            },
            "weaknesses": [
                {
                    "description": [
                        {"lang": "en", "value": "CWE-79"},
                        {"lang": "en", "value": "NVD-CWE-noinfo"},
                    ]
                }
            ],
            "references": [{"url": "https://example.invalid/advisory"}],
            "configurations": [
                {
                    "nodes": [
                        {"cpeMatch": [{"criteria": "cpe:2.3:a:apache:http_server:*:*:*:*:*:*:*:*"}]}
                    ]
                }
            ],
        }
    }


def test_fetch_severity_pages_through_all_results(monkeypatch):
    """Eski sürüm hep startIndex=0 istiyordu; sayfalama gerçekten ilerlemeli."""
    pages = [
        {"totalResults": 5, "vulnerabilities": [_cve(f"CVE-2026-0000{i}") for i in (1, 2)]},
        {"totalResults": 5, "vulnerabilities": [_cve(f"CVE-2026-0000{i}") for i in (3, 4)]},
        {"totalResults": 5, "vulnerabilities": [_cve("CVE-2026-00005")]},
    ]
    seen_indexes = []

    def fake_get_json(url, params=None, headers=None, **kwargs):
        seen_indexes.append(params["startIndex"])
        return pages[len(seen_indexes) - 1]

    monkeypatch.setattr(fetch_nvd, "get_json", fake_get_json)

    end = datetime(2026, 7, 27, tzinfo=UTC)
    records, errors = fetch_nvd.fetch_severity(
        "CRITICAL",
        5,
        fetch_nvd.date_windows(end - timedelta(days=60), end),
        results_per_page=2,
        sleep=lambda s: None,
    )

    assert errors == []
    assert seen_indexes == [0, 2, 4], "startIndex sayfa sayfa ilerlemeli"
    assert len(records) == 5


def test_fetch_severity_stops_when_the_target_is_reached(monkeypatch):
    calls = []

    def fake_get_json(url, params=None, headers=None, **kwargs):
        calls.append(params["startIndex"])
        return {
            "totalResults": 100,
            "vulnerabilities": [_cve(f"CVE-2026-{i:05d}") for i in range(10)],
        }

    monkeypatch.setattr(fetch_nvd, "get_json", fake_get_json)

    end = datetime(2026, 7, 27, tzinfo=UTC)
    records, _ = fetch_nvd.fetch_severity(
        "HIGH", 3, fetch_nvd.date_windows(end - timedelta(days=60), end), sleep=lambda s: None
    )

    assert len(records) == 3
    assert len(calls) == 1, "hedefe ulaşınca fazladan istek atılmamalı"


def test_fetch_severity_applies_the_publication_window(monkeypatch):
    captured = {}

    def fake_get_json(url, params=None, headers=None, **kwargs):
        captured.update(params)
        return {"totalResults": 1, "vulnerabilities": [_cve("CVE-2026-00001")]}

    monkeypatch.setattr(fetch_nvd, "get_json", fake_get_json)

    end = datetime(2026, 7, 27, tzinfo=UTC)
    fetch_nvd.fetch_severity(
        "CRITICAL", 1, fetch_nvd.date_windows(end - timedelta(days=60), end), sleep=lambda s: None
    )

    assert captured["pubStartDate"].startswith("2026-05-28")
    assert captured["pubEndDate"].startswith("2026-07-27")
    assert "noRejected" in captured, "reddedilen kayıtlar API tarafında da elenmeli"


def test_fetch_severity_reports_errors_without_losing_other_windows(monkeypatch):
    responses = [
        http_fetch.FetchError("sunucu düştü"),
        {"totalResults": 1, "vulnerabilities": [_cve("CVE-2026-00009")]},
    ]

    def fake_get_json(url, params=None, headers=None, **kwargs):
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(fetch_nvd, "get_json", fake_get_json)

    end = datetime(2026, 7, 27, tzinfo=UTC)
    records, errors = fetch_nvd.fetch_severity(
        "CRITICAL",
        5,
        fetch_nvd.date_windows(end - timedelta(days=180), end),
        sleep=lambda s: None,
    )

    assert len(errors) == 1, "başarısız dilim yutulmamalı"
    assert len(records) == 1, "diğer dilim yine de çekilmeli"


# ── NVD: tekilleştirme ve eleme ──────────────────────────────────
def test_fetch_severity_deduplicates_by_cve_id(monkeypatch):
    def fake_get_json(url, params=None, headers=None, **kwargs):
        return {
            "totalResults": 2,
            "vulnerabilities": [_cve("CVE-2026-00001"), _cve("CVE-2026-00001")],
        }

    monkeypatch.setattr(fetch_nvd, "get_json", fake_get_json)

    end = datetime(2026, 7, 27, tzinfo=UTC)
    records, _ = fetch_nvd.fetch_severity(
        "CRITICAL", 10, fetch_nvd.date_windows(end - timedelta(days=60), end),
        sleep=lambda s: None,
    )

    assert len(records) == 1, "aynı CVE ID'si bir kez sayılmalı"


def test_nvd_chunks_deduplicate_across_severity_queries():
    record = fetch_nvd.normalize_cve(_cve("CVE-2026-00001"))
    chunks = nvd_chunks([record, dict(record), record])

    assert len(chunks) == 1


@pytest.mark.parametrize(
    "cve",
    [
        _cve("CVE-2026-00002", status="Rejected"),
        _cve("CVE-2026-00003", description="** REJECT ** DO NOT USE THIS CANDIDATE."),
        _cve("CVE-2026-00004", description=""),
    ],
    ids=["vulnStatus-rejected", "reject-in-description", "no-description"],
)
def test_normalize_cve_drops_unusable_records(cve):
    assert fetch_nvd.normalize_cve(cve) is None


def test_normalize_cve_captures_the_required_metadata():
    record = fetch_nvd.normalize_cve(_cve("CVE-2026-00001"))

    assert record["cve_id"] == "CVE-2026-00001"
    assert record["severity"] == "CRITICAL"
    assert record["cvss_score"] == 9.8
    assert record["cvss_vector"].startswith("CVSS:3.1/")
    assert record["cvss_version"] == "3.1"
    assert record["cwe"] == ["CWE-79"], "bilgi taşımayan NVD-CWE-* değerleri elenmeli"
    assert record["published"] == "2026-01-01T00:00:00.000"
    assert record["last_modified"] == "2026-01-02T00:00:00.000"
    assert record["references"] == ["https://example.invalid/advisory"]
    assert record["vendors"] == ["apache"]
    assert record["products"] == ["http_server"]


def test_nvd_chunk_text_contains_the_searchable_metadata():
    chunk = nvd_chunks([fetch_nvd.normalize_cve(_cve("CVE-2026-00001"))])[0]

    assert chunk["source"] == "nvd"
    assert chunk["source_type"] == "nvd-cve"
    assert chunk["severity"] == "CRITICAL"
    assert "CVE-2026-00001" in chunk["text"]
    assert "apache" in chunk["text"].lower()
    assert chunk["metadata"]["cvss_score"] == 9.8


# ── NVD: başarısız indirme geçerli dosyayı ezmemeli ──────────────
def test_failed_fetch_does_not_overwrite_existing_data(tmp_path, monkeypatch):
    output = tmp_path / "cve_sample.json"
    original = {"source": "nvd", "count": 1, "cves": [{"cve_id": "CVE-2020-0001"}]}
    output.write_text(json.dumps(original), encoding="utf-8")

    def always_fails(url, params=None, headers=None, **kwargs):
        raise http_fetch.FetchError("NVD ulaşılamıyor")

    monkeypatch.setattr(fetch_nvd, "get_json", always_fails)
    monkeypatch.setattr(fetch_nvd.time, "sleep", lambda s: None)

    code = fetch_nvd.main(["--severity", "CRITICAL", "--months", "4", "--output", str(output)])

    assert code == 1
    assert json.loads(output.read_text(encoding="utf-8")) == original


def test_partial_fetch_does_not_overwrite_without_explicit_permission(tmp_path, monkeypatch):
    """Bazı dilimler başarısızsa mevcut dosya sessizce eksik veriyle değişmemeli."""
    output = tmp_path / "cve_sample.json"
    original = {"source": "nvd", "count": 99, "cves": [{"cve_id": "CVE-2020-0001"}]}
    output.write_text(json.dumps(original), encoding="utf-8")

    state = {"calls": 0}

    def flaky(url, params=None, headers=None, **kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            return {"totalResults": 1, "vulnerabilities": [_cve("CVE-2026-00001")]}
        raise http_fetch.FetchError("dilim başarısız")

    monkeypatch.setattr(fetch_nvd, "get_json", flaky)
    monkeypatch.setattr(fetch_nvd.time, "sleep", lambda s: None)

    code = fetch_nvd.main(
        ["--severity", "CRITICAL", "--target", "CRITICAL=50", "--months", "12",
         "--output", str(output)]
    )

    assert code == 1
    assert json.loads(output.read_text(encoding="utf-8")) == original


def test_successful_fetch_writes_normalized_payload(tmp_path, monkeypatch):
    output = tmp_path / "cve_sample.json"

    def fake_get_json(url, params=None, headers=None, **kwargs):
        return {"totalResults": 1, "vulnerabilities": [_cve("CVE-2026-00001")]}

    monkeypatch.setattr(fetch_nvd, "get_json", fake_get_json)
    monkeypatch.setattr(fetch_nvd.time, "sleep", lambda s: None)

    code = fetch_nvd.main(
        ["--severity", "CRITICAL", "--target", "CRITICAL=1", "--months", "4",
         "--output", str(output)]
    )

    assert code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["count"] == 1
    assert payload["cves"][0]["cve_id"] == "CVE-2026-00001"
    assert payload["window"]["end"] >= payload["window"]["start"]


# ── CISA KEV ─────────────────────────────────────────────────────
def _kev_entry(identifier, ransomware="Unknown", date_added="2026-01-01"):
    return {
        "cveID": identifier,
        "vendorProject": "ExampleVendor",
        "product": "ExampleProduct",
        "vulnerabilityName": "Example Remote Code Execution Vulnerability",
        "dateAdded": date_added,
        "shortDescription": "Örnek bir uzaktan kod çalıştırma zafiyeti.",
        "requiredAction": "Satıcı talimatlarına göre yamayı uygulayın.",
        "dueDate": "2026-01-15",
        "knownRansomwareCampaignUse": ransomware,
        "notes": "https://example.invalid/advisory",
        "cwes": ["CWE-502"],
    }


def test_kev_normalize_keeps_every_required_field():
    record = fetch_cisa_kev.normalize_entry(_kev_entry("CVE-2026-00001", "Known"))

    assert record["cve_id"] == "CVE-2026-00001"
    assert record["vendor_project"] == "ExampleVendor"
    assert record["product"] == "ExampleProduct"
    assert record["vulnerability_name"].startswith("Example")
    assert record["short_description"]
    assert record["date_added"] == "2026-01-01"
    assert record["required_action"]
    assert record["due_date"] == "2026-01-15"
    assert record["known_ransomware_campaign_use"] == "Known"
    assert record["notes"]
    assert record["cwes"] == ["CWE-502"]


def test_kev_selection_prioritises_ransomware_entries():
    records = [
        fetch_cisa_kev.normalize_entry(_kev_entry("CVE-2026-1", "Unknown", "2026-06-01")),
        fetch_cisa_kev.normalize_entry(_kev_entry("CVE-2026-2", "Known", "2020-01-01")),
        fetch_cisa_kev.normalize_entry(_kev_entry("CVE-2026-3", "Unknown", "2026-07-01")),
    ]

    selected = fetch_cisa_kev.select_entries(records, limit=2)

    assert [r["cve_id"] for r in selected] == ["CVE-2026-2", "CVE-2026-3"], (
        "fidye yazılımı kaydı en eski olsa da önce gelmeli, sonra en güncel kayıt"
    )


def test_kev_chunk_marks_ransomware_in_both_text_and_metadata():
    record = fetch_cisa_kev.normalize_entry(_kev_entry("CVE-2026-00001", "Known"))
    chunk = kev_chunks([record])[0]

    assert chunk["source"] == "cisa-kev"
    assert chunk["source_type"] == "cisa-kev"
    assert chunk["metadata"]["known_ransomware"] is True
    assert "ransomware" in chunk["text"].lower()
    assert "CISA KEV" in chunk["text"], "kaynak metinde açıkça görünmeli"


def test_kev_chunk_without_ransomware_is_not_marked():
    record = fetch_cisa_kev.normalize_entry(_kev_entry("CVE-2026-00002", "Unknown"))
    chunk = kev_chunks([record])[0]

    assert chunk["metadata"]["known_ransomware"] is False
    assert "Known ransomware campaign use: Unknown" in chunk["text"]


def test_kev_chunk_is_enriched_from_nvd_but_stays_independent():
    kev_record = fetch_cisa_kev.normalize_entry(_kev_entry("CVE-2026-00001", "Known"))
    nvd_record = fetch_nvd.normalize_cve(_cve("CVE-2026-00001"))

    chunk = kev_chunks([kev_record], [nvd_record])[0]

    assert chunk["severity"] == "CRITICAL", "NVD'den severity devralınmalı"
    assert chunk["metadata"]["nvd_enriched"] is True
    # Zenginleştirme kaydı NVD chunk'ına dönüştürmemeli: ayrı kimlik, ayrı kaynak.
    assert chunk["uid"] == "cisa-kev::CVE-2026-00001"


def test_kev_deduplicates_by_cve_id():
    record = fetch_cisa_kev.normalize_entry(_kev_entry("CVE-2026-00001", "Known"))
    assert len(kev_chunks([record, dict(record)])) == 1


# ── MITRE ATT&CK ─────────────────────────────────────────────────
def _stix_object(obj_type, attack_ident, name, **extra):
    return {
        "type": obj_type,
        "id": f"{obj_type}--{attack_ident.lower()}",
        "name": name,
        "description": f"{name} açıklaması.",
        "external_references": [
            {
                "source_name": "mitre-attack",
                "external_id": attack_ident,
                "url": f"https://attack.mitre.org/{attack_ident}",
            }
        ],
        **extra,
    }


def _bundle():
    return {
        "objects": [
            _stix_object("intrusion-set", "G0032", "Lazarus Group",
                         aliases=["Lazarus Group", "HIDDEN COBRA", "Diamond Sleet"]),
            _stix_object("intrusion-set", "G9999", "Retired Group", revoked=True),
            _stix_object("intrusion-set", "G8888", "Deprecated Group", x_mitre_deprecated=True),
            _stix_object("attack-pattern", "T1566.001", "Spearphishing Attachment",
                         kill_chain_phases=[{"kill_chain_name": "mitre-attack",
                                             "phase_name": "initial-access"}],
                         x_mitre_platforms=["Windows"], x_mitre_is_subtechnique=True),
            _stix_object("attack-pattern", "T1059", "Command and Scripting Interpreter"),
            _stix_object("malware", "S0002", "ExampleMalware"),
            _stix_object("tool", "S0003", "ExampleTool"),
            _stix_object("campaign", "C0001", "Example Campaign"),
            {
                "type": "relationship",
                "id": "relationship--1",
                "relationship_type": "uses",
                "source_ref": "intrusion-set--g0032",
                "target_ref": "attack-pattern--t1566.001",
                "description": "Lazarus Group spearphishing ekleri kullandı.",
            },
            {
                "type": "relationship",
                "id": "relationship--2",
                "relationship_type": "uses",
                "source_ref": "intrusion-set--g0032",
                "target_ref": "malware--s0002",
                "description": "Lazarus Group ExampleMalware dağıttı.",
            },
            {
                "type": "relationship",
                "id": "relationship--3",
                "relationship_type": "mitigates",
                "source_ref": "intrusion-set--g0032",
                "target_ref": "attack-pattern--t1059",
            },
        ]
    }


def test_parse_bundle_extracts_every_concept_type():
    parsed = fetch_mitre_attack.parse_bundle(_bundle())

    assert set(parsed["groups"]) == {"G0032"}
    assert set(parsed["techniques"]) == {"T1566.001", "T1059"}
    assert set(parsed["software"]) == {"S0002", "S0003"}
    assert set(parsed["campaigns"]) == {"C0001"}


def test_parse_bundle_skips_revoked_and_deprecated_objects():
    parsed = fetch_mitre_attack.parse_bundle(_bundle())

    assert "G9999" not in parsed["groups"], "geri çekilmiş grup alınmamalı"
    assert "G8888" not in parsed["groups"], "kullanımdan kaldırılmış grup alınmamalı"


def test_parse_bundle_resolves_group_relationships_to_attack_ids():
    parsed = fetch_mitre_attack.parse_bundle(_bundle())
    relationships = parsed["relationships"]

    assert len(relationships) == 2, "yalnızca 'uses' ilişkileri tutulmalı"

    by_kind = {r["target_kind"]: r for r in relationships}
    assert by_kind["technique"]["source_attack_id"] == "G0032"
    assert by_kind["technique"]["target_attack_id"] == "T1566.001"
    assert by_kind["technique"]["source_name"] == "Lazarus Group"
    assert "HIDDEN COBRA" in by_kind["technique"]["source_aliases"]
    assert by_kind["software"]["target_attack_id"] == "S0002"


def test_technique_records_carry_tactic_platform_and_parent():
    parsed = fetch_mitre_attack.parse_bundle(_bundle())
    technique = parsed["techniques"]["T1566.001"]

    assert technique["tactics"] == ["initial-access"]
    assert technique["platforms"] == ["Windows"]
    assert technique["parent_id"] == "T1566"
    assert technique["is_subtechnique"] is True


def test_select_keeps_all_groups_and_limits_techniques():
    parsed = fetch_mitre_attack.parse_bundle(_bundle())
    selected = fetch_mitre_attack.select(
        parsed, max_techniques=1, max_software=1, max_relationship_sources=0
    )

    assert [g["attack_id"] for g in selected["groups"]] == ["G0032"]
    assert len(selected["techniques"]) == 1
    # Gruplarca kullanılan teknik önce gelmeli; T1059'un hiç kullanımı yok.
    assert selected["techniques"][0]["attack_id"] == "T1566.001"


def test_relationship_chunks_group_by_source_and_split_into_parts():
    relationships = [
        {
            "source_attack_id": "G0032",
            "source_name": "Lazarus Group",
            "source_aliases": ["HIDDEN COBRA"],
            "relationship_type": "uses",
            "target_attack_id": f"T{1000 + i}",
            "target_name": f"Teknik {i}",
            "target_kind": "technique",
            "description": "kanıt cümlesi",
        }
        for i in range(5)
    ]

    chunks = attack_relationship_chunks(relationships, per_chunk=2)

    assert len(chunks) == 3, "5 ilişki, 2'şerlik partiler -> 3 chunk"
    assert all(c["source"] == "mitre-attack-relationship" for c in chunks)
    assert [c["source_id"] for c in chunks] == [
        "G0032-technique-1", "G0032-technique-2", "G0032-technique-3"
    ]
    assert all("G0032" in c["text"] and "Lazarus Group" in c["text"] for c in chunks)
    assert all("HIDDEN COBRA" in c["text"] for c in chunks), "takma adlar her parçada olmalı"
    assert chunks[0]["metadata"]["total_targets"] == 5


def test_relationship_chunks_are_deterministic():
    relationships = [
        {
            "source_attack_id": "G0032", "source_name": "Lazarus Group", "source_aliases": [],
            "relationship_type": "uses", "target_attack_id": target,
            "target_name": target, "target_kind": "technique", "description": "",
        }
        for target in ("T1003", "T1566", "T1059")
    ]

    first = attack_relationship_chunks(relationships)
    second = attack_relationship_chunks(list(reversed(relationships)))

    assert [c["uid"] for c in first] == [c["uid"] for c in second]
    assert [c["text"] for c in first] == [c["text"] for c in second]


def test_attack_id_returns_none_for_objects_without_mitre_reference():
    assert fetch_mitre_attack.attack_id({"external_references": [{"source_name": "capec"}]}) is None

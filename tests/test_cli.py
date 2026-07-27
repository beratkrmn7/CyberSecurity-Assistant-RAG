"""CLI'ın sunucu modu: SSE çözümleme, istek gövdesi ve ekran çıktısı.

Hiçbiri sunucu ya da model gerektirmez — istemci sahte bir nesneyle
değiştiriliyor. Sınanan şey taşıma katmanının sözleşmesi: doğru gövde gidiyor
mu, parçalara bölünmüş bir akış doğru çözülüyor mu, sunucu yokken kullanıcı ne
görüyor.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import requests

import cli_app
from cli_app import (
    SSEDecoder,
    build_ask_payload,
    build_parser,
    format_metrics,
    render_sources,
)

ROOT = Path(__file__).resolve().parent.parent


# ── SSE çözümleme ────────────────────────────────────────────────
def sse(payload):
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def test_tek_parcada_gelen_olaylar_cozulur():
    decoder = SSEDecoder()
    data = sse({"type": "token", "text": "a"}) + sse({"type": "done"})

    assert list(decoder.feed(data)) == [
        {"type": "token", "text": "a"},
        {"type": "done"},
    ]


def test_bayt_bayt_bolunmus_akis_cozulur():
    """Ağ parçaları olay sınırlarıyla hizalı gelmez; en kötü durum tek bayt."""
    decoder = SSEDecoder()
    data = sse({"type": "token", "text": "merhaba"}) + sse(
        {"type": "metrics", "total_ms": 12.5}
    )

    events = []
    for index in range(len(data)):
        events.extend(decoder.feed(data[index : index + 1]))

    assert events == [
        {"type": "token", "text": "merhaba"},
        {"type": "metrics", "total_ms": 12.5},
    ]


def test_cok_baytli_karakter_parcalar_arasinda_bolunse_de_cozulur():
    """Türkçe karakterler UTF-8'de çok baytlı; parça ortasında bölünebilirler."""
    decoder = SSEDecoder()
    data = sse({"type": "token", "text": "zafiyetleri güçlü"})

    events = []
    for index in range(0, len(data), 3):
        events.extend(decoder.feed(data[index : index + 3]))

    assert events == [{"type": "token", "text": "zafiyetleri güçlü"}]


def test_yarim_olay_tamamlanana_kadar_bekletilir():
    decoder = SSEDecoder()
    raw = sse({"type": "token", "text": "x"})

    assert list(decoder.feed(raw[:10])) == []
    assert list(decoder.feed(raw[10:])) == [{"type": "token", "text": "x"}]


def test_bozuk_olay_akisi_dusurmez():
    decoder = SSEDecoder()
    data = b"data: {bozuk json\n\n" + sse({"type": "done"})

    assert list(decoder.feed(data)) == [{"type": "done"}]


def test_data_disi_satirlar_yok_sayilir():
    decoder = SSEDecoder()
    data = b": yorum satiri\n\n" + sse({"type": "done"})

    assert list(decoder.feed(data)) == [{"type": "done"}]


# ── İstek gövdesi ────────────────────────────────────────────────
def test_istek_govdesi_web_arayuzuyle_ayni_alanlari_tasir():
    payload = build_ask_payload(
        "Apache zafiyetleri neler?",
        "oturum-1",
        history=[{"role": "user", "content": "önceki", "extra": "atılmalı"}],
        severities=["CRITICAL"],
        sources=["nvd"],
    )

    assert payload == {
        "question": "Apache zafiyetleri neler?",
        "session_id": "oturum-1",
        "history": [{"role": "user", "content": "önceki"}],
        "severities": ["CRITICAL"],
        "sources": ["nvd"],
    }


def test_istek_govdesi_bos_gecmisle_de_calisir():
    payload = build_ask_payload("soru", "oturum")
    assert payload["history"] == []
    assert payload["severities"] == []
    assert payload["sources"] == []


# ── Biçimlendirme ────────────────────────────────────────────────
def test_metrik_ozeti_sureleri_saniyeye_cevirir():
    line = format_metrics(
        {
            "model_was_loaded_for_request": False,
            "retrieval_ms": 812.0,
            "queue_wait_ms": 0.0,
            "first_token_ms": 20600.0,
            "total_ms": 29750.0,
            "process_id": 4242,
        }
    )

    assert "retrieval 0.8 sn" in line
    assert "sıra 0.0 sn" in line
    assert "ilk token 20.6 sn" in line
    assert "toplam 29.8 sn" in line
    assert "pid 4242" in line
    assert "model yükleme" not in line, "ısınmış istekte yükleme satırı gösterilmemeli"


def test_metrik_ozeti_soguk_istekte_yukleme_suresini_gosterir():
    line = format_metrics(
        {
            "model_was_loaded_for_request": True,
            "model_load_ms": 31250.0,
            "retrieval_ms": 900.0,
            "queue_wait_ms": 0.0,
            "first_token_ms": 20000.0,
            "total_ms": 52000.0,
            "process_id": 1,
        }
    )
    assert "model yükleme 31.2 sn" in line


def test_kaynak_satirlari_biciminde_kalir():
    lines = render_sources(
        [{"source": "nvd", "id": "CVE-1", "severity": "CRITICAL", "score": 0.512}]
    )
    assert lines == ["  - nvd | CVE-1 | CRITICAL | skor: 0.512"]


def test_severity_yoksa_tire_gosterilir():
    lines = render_sources(
        [{"source": "rapor.pdf", "id": "chunk_0", "severity": None, "score": 0.5}]
    )
    assert "| - |" in lines[0]


# ── Argümanlar ───────────────────────────────────────────────────
def test_varsayilan_mod_dogrudan_degil():
    """Doğrudan mod artık sessiz varsayılan değil; açıkça istenmeli."""
    assert build_parser().parse_args([]).direct is False
    assert build_parser().parse_args(["--direct"]).direct is True


def test_sunucu_adresi_degistirilebilir():
    args = build_parser().parse_args(["--server-url", "http://127.0.0.1:9999"])
    assert args.server_url == "http://127.0.0.1:9999"


# ── Sahte istemciyle uçtan uca CLI akışı ─────────────────────────
class FakeClient:
    """`ApiClient` yerine geçer; ağ yok."""

    def __init__(self, events=None, status=None, score=None, ask_error=None):
        self.events = events or []
        self.status = status or {
            "process_id": 999,
            "chat_model": "qwen3-4b",
            "model_state": "ready",
        }
        self.score_response = score
        self.ask_error = ask_error
        self.payloads = []
        self.scored = []

    def runtime(self):
        return self.status

    def ask(self, payload):
        self.payloads.append(payload)
        if self.ask_error:
            raise self.ask_error
        yield from self.events

    def score(self, question):
        self.scored.append(question)
        return self.score_response


def run_cli(monkeypatch, capsys, client, inputs):
    """CLI'yı sahte istemci ve hazır girdilerle çalıştırır."""
    monkeypatch.setattr(cli_app, "ApiClient", lambda *a, **k: client)

    queue = list(inputs)

    def fake_input(_prompt=""):
        if not queue:
            raise EOFError
        return queue.pop(0)

    monkeypatch.setattr("builtins.input", fake_input)
    code = cli_app.run_api_mode("http://127.0.0.1:8000")
    return code, capsys.readouterr()


def test_cli_akan_tokenlari_kaynaklari_ve_metrikleri_yazar(monkeypatch, capsys):
    client = FakeClient(
        events=[
            {"type": "start", "request_id": "abc123", "process_id": 999},
            {"type": "status", "phase": "retrieving"},
            {
                "type": "sources",
                "sources": [
                    {
                        "source": "nvd",
                        "id": "CVE-1",
                        "severity": "CRITICAL",
                        "score": 0.51,
                    }
                ],
            },
            {"type": "status", "phase": "generating"},
            {"type": "token", "text": "Lazarus "},
            {"type": "token", "text": "phishing kullanıyor."},
            {
                "type": "done",
                "answer": "Lazarus phishing kullanıyor.",
                "generated": True,
            },
            {
                "type": "metrics",
                "retrieval_ms": 800.0,
                "queue_wait_ms": 0.0,
                "first_token_ms": 20000.0,
                "total_ms": 28000.0,
                "process_id": 999,
                "model_was_loaded_for_request": False,
            },
        ]
    )

    code, captured = run_cli(monkeypatch, capsys, client, ["Lazarus kim?"])

    assert code == 0
    assert "Lazarus phishing kullanıyor." in captured.out
    assert "nvd | CVE-1 | CRITICAL" in captured.out
    assert "ilk token 20.0 sn" in captured.out
    assert "pid 999" in captured.out
    # Aşama etiketi sunucudan geliyor, tahminle değil.
    assert "Kayıtlar aranıyor" in captured.out


def test_cli_dogru_govdeyi_gonderir_ve_gecmisi_biriktirir(monkeypatch, capsys):
    client = FakeClient(
        events=[
            {"type": "done", "answer": "cevap", "generated": True},
            {"type": "metrics", "total_ms": 1.0, "process_id": 1},
        ]
    )

    run_cli(monkeypatch, capsys, client, ["ilk soru", "ikinci soru"])

    assert len(client.payloads) == 2
    assert client.payloads[0]["question"] == "ilk soru"
    assert client.payloads[0]["history"] == []
    # İkinci soru önceki turu taşımalı; yoksa takip soruları çalışmaz.
    assert client.payloads[1]["history"] == [
        {"role": "user", "content": "ilk soru"},
        {"role": "assistant", "content": "cevap"},
    ]
    # Oturum kimliği turlar arasında sabit kalmalı.
    assert client.payloads[0]["session_id"] == client.payloads[1]["session_id"]


def test_cli_reddedilen_soruyu_gosterir(monkeypatch, capsys):
    client = FakeClient(
        events=[
            {"type": "sources", "sources": []},
            {
                "type": "done",
                "answer": "Bu soru bir konu belirtmiyor.",
                "generated": False,
                "below_threshold": False,
            },
            {"type": "metrics", "total_ms": 3.0, "process_id": 1, "generated": False},
        ]
    )

    _code, captured = run_cli(monkeypatch, capsys, client, ["cevap ver"])

    assert "Bu soru bir konu belirtmiyor." in captured.out


def test_cli_sunucu_hatasini_gosterir(monkeypatch, capsys):
    client = FakeClient(events=[{"type": "error", "message": "Modeller hazır değil"}])

    _code, captured = run_cli(monkeypatch, capsys, client, ["soru"])

    assert "Modeller hazır değil" in captured.err


def test_cli_sunucu_yokken_yol_gosterir(monkeypatch, capsys):
    def unreachable(*_a, **_k):
        raise requests.ConnectionError("bağlantı yok")

    client = FakeClient()
    client.runtime = unreachable

    code, captured = run_cli(monkeypatch, capsys, client, [])

    assert code == 1
    assert "ulaşılamadı" in captured.err
    assert "run_app.py" in captured.err, "kullanıcıya nasıl başlatacağı söylenmeli"
    assert "--direct" in captured.err


def test_skor_komutu_score_ucunu_kullanir(monkeypatch, capsys):
    client = FakeClient(
        score={
            "min_score": 0.42,
            "results": [
                {
                    "score": 0.512,
                    "source": "nvd",
                    "id": "CVE-1",
                    "severity": "CRITICAL",
                    "passes": True,
                },
                {
                    "score": 0.310,
                    "source": "nvd",
                    "id": "CVE-2",
                    "severity": None,
                    "passes": False,
                },
            ],
        }
    )

    _code, captured = run_cli(monkeypatch, capsys, client, ["/skor Apache zafiyetleri"])

    assert client.scored == ["Apache zafiyetleri"]
    assert client.payloads == [], "/skor üretim çağırmamalı"
    assert "GECER" in captured.out and "eler" in captured.out
    assert "0.512" in captured.out


def test_skor_komutu_bos_sorguda_kullanim_gosterir(monkeypatch, capsys):
    client = FakeClient(score={"min_score": 0.42, "results": []})

    _code, captured = run_cli(monkeypatch, capsys, client, ["/skor"])

    assert "kullanım: /skor" in captured.out
    assert client.scored == []


# ── Süreç izolasyonu ─────────────────────────────────────────────
def test_varsayilan_cli_foundry_sdk_import_etmez():
    """CLI'nın ikinci bir model kopyası açmadığı garantisi burada sınanıyor.

    Ayrı bir süreçte kontrol ediliyor: aynı test oturumunda başka bir test
    `src.rag_core`'u zaten import etmiş olabilir ve sonuç yanıltıcı çıkardı.
    """
    code = (
        "import sys; import cli_app; "
        "print('foundry' if 'foundry_local_sdk' in sys.modules else 'temiz'); "
        "print('ragcore' if 'src.rag_core' in sys.modules else 'temiz')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["temiz", "temiz"], (
        "Varsayılan CLI modu Foundry Local SDK'sını yüklüyor; "
        "ikinci model kopyası riski geri geldi."
    )


def test_dogrudan_mod_uyari_metni_acik():
    assert "ayrı bir yerel model kopyası" in cli_app.DIRECT_MODE_WARNING
    assert "web sunucusuyla birlikte çalıştırma" in cli_app.DIRECT_MODE_WARNING


@pytest.mark.parametrize(
    "phase,beklenen",
    [
        ("loading_models", "Modeller yükleniyor…"),
        ("retrieving", "Kayıtlar aranıyor…"),
        ("queued", "Üretim sırası bekleniyor…"),
        ("generating", "Cevap üretiliyor…"),
    ],
)
def test_asama_etiketleri_sunucu_fazlariyla_eslesir(phase, beklenen):
    assert cli_app.PHASE_LABELS[phase] == beklenen
